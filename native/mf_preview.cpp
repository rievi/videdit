#include <windows.h>
#include <mfapi.h>
#include <mfidl.h>
#include <mfreadwrite.h>
#include <propvarutil.h>
#include <wrl/client.h>

#include <cstdio>
#include <cstdlib>
#include <fcntl.h>
#include <io.h>
#include <vector>

using Microsoft::WRL::ComPtr;

constexpr LONGLONG timestamp_tolerance = 20;  // Two microseconds in Media Foundation units.
constexpr auto video_stream = MF_SOURCE_READER_FIRST_VIDEO_STREAM;

struct Reader {
    ComPtr<IMFSourceReader> source;
    ComPtr<IMFMediaType> output;
    UINT32 width, height, canvas_width, canvas_height;
    std::vector<BYTE> rgb;
};

bool read_output_type(IMFSourceReader* reader, ComPtr<IMFMediaType>& type,
                      UINT32 width, UINT32 height) {
    GUID subtype;
    UINT32 actual_width, actual_height;
    return SUCCEEDED(reader->GetCurrentMediaType(video_stream, &type)) &&
           SUCCEEDED(type->GetGUID(MF_MT_SUBTYPE, &subtype)) && subtype == MFVideoFormat_RGB32 &&
           SUCCEEDED(MFGetAttributeSize(type.Get(), MF_MT_FRAME_SIZE, &actual_width, &actual_height)) &&
           actual_width == width && actual_height == height;
}

void copy_rgb(const BYTE* row, LONG pitch, Reader& reader) {
    const auto left = (reader.canvas_width - reader.width) / 2;
    const auto top = (reader.canvas_height - reader.height) / 2;
    for (UINT32 y = 0; y < reader.height; ++y, row += pitch) {
        auto* dest = reader.rgb.data() + ((top + y) * reader.canvas_width + left) * 3;
        for (UINT32 x = 0; x < reader.width; ++x, dest += 3) {
            dest[0] = row[x * 4 + 2];
            dest[1] = row[x * 4 + 1];
            dest[2] = row[x * 4];
        }
    }
}

bool copy_sample(IMFSample* sample, Reader& reader) {
    const auto width = reader.width;
    const auto height = reader.height;
    ComPtr<IMFMediaBuffer> buffer;
    if (FAILED(sample->ConvertToContiguousBuffer(&buffer))) return false;
    ComPtr<IMF2DBuffer> surface;
    BYTE* data = nullptr;
    if (SUCCEEDED(buffer.As(&surface))) {
        LONG pitch;
        if (FAILED(surface->Lock2D(&data, &pitch))) return false;
        bool ok = std::abs(pitch) >= static_cast<LONG>(width * 4);
        if (ok) copy_rgb(data, pitch, reader);
        surface->Unlock2D();
        return ok;
    }

    UINT32 stride;
    if (FAILED(reader.output->GetUINT32(MF_MT_DEFAULT_STRIDE, &stride))) return false;
    auto pitch = static_cast<LONG>(stride);
    if (std::abs(pitch) < static_cast<LONG>(width * 4)) return false;
    DWORD length;
    if (FAILED(buffer->Lock(&data, nullptr, &length))) return false;
    bool ok = length >= static_cast<UINT32>(std::abs(pitch)) * height;
    if (ok) {
        if (pitch < 0) data -= static_cast<LONGLONG>(height - 1) * pitch;
        copy_rgb(data, pitch, reader);
    }
    buffer->Unlock();
    return ok;
}

bool open_reader(const wchar_t* path, Reader& reader) {
    ComPtr<IMFAttributes> attributes;
    if (FAILED(MFCreateAttributes(&attributes, 1)) ||
        FAILED(attributes->SetUINT32(MF_SOURCE_READER_ENABLE_ADVANCED_VIDEO_PROCESSING, TRUE))) {
        return false;
    }
    if (FAILED(MFCreateSourceReaderFromURL(path, attributes.Get(), &reader.source)) ||
        FAILED(reader.source->SetStreamSelection(MF_SOURCE_READER_ALL_STREAMS, FALSE)) ||
        FAILED(reader.source->SetStreamSelection(video_stream, TRUE))) {
        return false;
    }
    ComPtr<IMFMediaType> requested;
    if (FAILED(MFCreateMediaType(&requested)) ||
        FAILED(requested->SetGUID(MF_MT_MAJOR_TYPE, MFMediaType_Video)) ||
        FAILED(requested->SetGUID(MF_MT_SUBTYPE, MFVideoFormat_RGB32)) ||
        FAILED(MFSetAttributeSize(requested.Get(), MF_MT_FRAME_SIZE, reader.width, reader.height)) ||
        FAILED(reader.source->SetCurrentMediaType(video_stream, nullptr, requested.Get())) ||
        !read_output_type(reader.source.Get(), reader.output, reader.width, reader.height)) {
        return false;
    }

    reader.rgb.resize(reader.canvas_width * reader.canvas_height * 3);
    return true;
}

bool read_frame(Reader& reader, LONGLONG target, LONGLONG seek, bool exact) {
    if (target < 0 || seek < -1) return false;
    // A negative seek means continue delivering decoded samples from this reader.
    if (seek >= 0) {
        PROPVARIANT position;
        if (FAILED(InitPropVariantFromInt64(seek, &position))) return false;
        auto result = reader.source->SetCurrentPosition(GUID_NULL, position);
        PropVariantClear(&position);
        if (FAILED(result)) return false;
    }
    for (;;) {
        DWORD flags;
        LONGLONG timestamp;
        ComPtr<IMFSample> sample;
        if (FAILED(reader.source->ReadSample(video_stream, 0, nullptr, &flags, &timestamp, &sample)) ||
            (flags & (MF_SOURCE_READERF_ENDOFSTREAM | MF_SOURCE_READERF_ERROR))) {
            return false;
        }
        if ((flags & MF_SOURCE_READERF_CURRENTMEDIATYPECHANGED) &&
            !read_output_type(reader.source.Get(), reader.output, reader.width, reader.height)) {
            return false;
        }
        if (!sample || timestamp < target - timestamp_tolerance) continue;
        LONGLONG sample_time;
        if (FAILED(sample->GetSampleTime(&sample_time)) || sample_time != timestamp ||
            (exact && timestamp > target + timestamp_tolerance)) {
            return false;
        }
        return copy_sample(sample.Get(), reader);
    }
}

bool write_frame(const Reader& reader) {
    return std::fwrite(reader.rgb.data(), 1, reader.rgb.size(), stdout) == reader.rgb.size();
}

bool serve(Reader& reader) {
    LONGLONG target, seek;
    int exact;
    while (std::scanf("%lld %lld %d", &target, &seek, &exact) == 3) {
        if (!read_frame(reader, target, seek, exact != 0)) {
            std::fputc(0, stdout);
            std::fflush(stdout);
            return false;
        }
        if (std::fputc(1, stdout) == EOF || !write_frame(reader) || std::fflush(stdout) != 0) {
            return false;
        }
    }
    return true;
}

int wmain(int argc, wchar_t** argv) {
    if (argc != 7) return 1;
    const bool server = wcscmp(argv[1], L"--serve") == 0;
    const auto width = _wtoi(argv[server ? 3 : 5]);
    const auto height = _wtoi(argv[server ? 4 : 6]);
    const auto canvas_width = server ? _wtoi(argv[5]) : 768;
    const auto canvas_height = server ? _wtoi(argv[6]) : 432;
    if (width < 2 || width > canvas_width || height < 2 || height > canvas_height ||
        canvas_width > 1920 || canvas_height > 1080 || _setmode(_fileno(stdout), _O_BINARY) == -1) {
        return 1;
    }
    if (FAILED(CoInitializeEx(nullptr, COINIT_MULTITHREADED))) return 1;
    bool ok = false;
    if (SUCCEEDED(MFStartup(MF_VERSION))) {
        {
            Reader reader{{}, {}, static_cast<UINT32>(width), static_cast<UINT32>(height),
                          static_cast<UINT32>(canvas_width), static_cast<UINT32>(canvas_height), {}};
            if (open_reader(argv[server ? 2 : 1], reader)) {
                if (server) {
                    ok = serve(reader);
                } else {
                    const auto seek = _wtoi64(argv[3]);
                    ok = read_frame(reader, _wtoi64(argv[2]), seek ? seek : -1, _wtoi(argv[4]) != 0) &&
                         write_frame(reader);
                }
            }
        }
        MFShutdown();
    }
    CoUninitialize();
    return ok ? 0 : 1;
}
