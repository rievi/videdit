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

constexpr int preview_width = 768;
constexpr int preview_height = 432;
constexpr LONGLONG timestamp_tolerance = 20;  // Two microseconds in Media Foundation units.
constexpr auto video_stream = MF_SOURCE_READER_FIRST_VIDEO_STREAM;

bool read_output_type(IMFSourceReader* reader, ComPtr<IMFMediaType>& type,
                      UINT32 width, UINT32 height) {
    GUID subtype;
    UINT32 actual_width, actual_height;
    return SUCCEEDED(reader->GetCurrentMediaType(video_stream, &type)) &&
           SUCCEEDED(type->GetGUID(MF_MT_SUBTYPE, &subtype)) && subtype == MFVideoFormat_RGB32 &&
           SUCCEEDED(MFGetAttributeSize(type.Get(), MF_MT_FRAME_SIZE, &actual_width, &actual_height)) &&
           actual_width == width && actual_height == height;
}

bool write_rgb(const BYTE* row, LONG pitch, UINT32 width, UINT32 height) {
    std::vector<BYTE> canvas(preview_width * preview_height * 3);
    const auto left = (preview_width - width) / 2;
    const auto top = (preview_height - height) / 2;
    for (UINT32 y = 0; y < height; ++y, row += pitch) {
        auto* dest = canvas.data() + ((top + y) * preview_width + left) * 3;
        for (UINT32 x = 0; x < width; ++x, dest += 3) {
            dest[0] = row[x * 4 + 2];
            dest[1] = row[x * 4 + 1];
            dest[2] = row[x * 4];
        }
    }
    return std::fwrite(canvas.data(), 1, canvas.size(), stdout) == canvas.size();
}

bool write_sample(IMFSample* sample, IMFMediaType* type, UINT32 width, UINT32 height) {
    ComPtr<IMFMediaBuffer> buffer;
    if (FAILED(sample->ConvertToContiguousBuffer(&buffer))) return false;
    ComPtr<IMF2DBuffer> surface;
    BYTE* data = nullptr;
    if (SUCCEEDED(buffer.As(&surface))) {
        LONG pitch;
        if (FAILED(surface->Lock2D(&data, &pitch))) return false;
        bool ok = std::abs(pitch) >= static_cast<LONG>(width * 4) &&
                  write_rgb(data, pitch, width, height);
        surface->Unlock2D();
        return ok;
    }

    UINT32 stride;
    if (FAILED(type->GetUINT32(MF_MT_DEFAULT_STRIDE, &stride))) return false;
    auto pitch = static_cast<LONG>(stride);
    if (std::abs(pitch) < static_cast<LONG>(width * 4)) return false;
    DWORD length;
    if (FAILED(buffer->Lock(&data, nullptr, &length))) return false;
    bool ok = length >= static_cast<UINT32>(std::abs(pitch)) * height;
    if (ok) {
        if (pitch < 0) data -= static_cast<LONGLONG>(height - 1) * pitch;
        ok = write_rgb(data, pitch, width, height);
    }
    buffer->Unlock();
    return ok;
}

bool preview(const wchar_t* path, LONGLONG target, LONGLONG seek, bool exact,
             UINT32 width, UINT32 height) {
    ComPtr<IMFAttributes> attributes;
    if (FAILED(MFCreateAttributes(&attributes, 1)) ||
        FAILED(attributes->SetUINT32(MF_SOURCE_READER_ENABLE_ADVANCED_VIDEO_PROCESSING, TRUE))) {
        return false;
    }
    ComPtr<IMFSourceReader> reader;
    if (FAILED(MFCreateSourceReaderFromURL(path, attributes.Get(), &reader)) ||
        FAILED(reader->SetStreamSelection(MF_SOURCE_READER_ALL_STREAMS, FALSE)) ||
        FAILED(reader->SetStreamSelection(video_stream, TRUE))) {
        return false;
    }
    ComPtr<IMFMediaType> requested, output;
    if (FAILED(MFCreateMediaType(&requested)) ||
        FAILED(requested->SetGUID(MF_MT_MAJOR_TYPE, MFMediaType_Video)) ||
        FAILED(requested->SetGUID(MF_MT_SUBTYPE, MFVideoFormat_RGB32)) ||
        FAILED(MFSetAttributeSize(requested.Get(), MF_MT_FRAME_SIZE, width, height)) ||
        FAILED(reader->SetCurrentMediaType(video_stream, nullptr, requested.Get())) ||
        !read_output_type(reader.Get(), output, width, height)) {
        return false;
    }

    if (seek > 0) {
        PROPVARIANT position;
        if (FAILED(InitPropVariantFromInt64(seek, &position))) return false;
        auto result = reader->SetCurrentPosition(GUID_NULL, position);
        PropVariantClear(&position);
        if (FAILED(result)) return false;
    }
    for (;;) {
        DWORD flags;
        LONGLONG timestamp;
        ComPtr<IMFSample> sample;
        if (FAILED(reader->ReadSample(video_stream, 0, nullptr, &flags, &timestamp, &sample)) ||
            (flags & (MF_SOURCE_READERF_ENDOFSTREAM | MF_SOURCE_READERF_ERROR))) {
            return false;
        }
        if ((flags & MF_SOURCE_READERF_CURRENTMEDIATYPECHANGED) &&
            !read_output_type(reader.Get(), output, width, height)) {
            return false;
        }
        if (!sample || timestamp < target - timestamp_tolerance) continue;
        LONGLONG sample_time;
        if (FAILED(sample->GetSampleTime(&sample_time)) || sample_time != timestamp ||
            (exact && timestamp > target + timestamp_tolerance)) {
            return false;
        }
        return write_sample(sample.Get(), output.Get(), width, height);
    }
}

int wmain(int argc, wchar_t** argv) {
    if (argc != 7) return 1;
    auto target = _wtoi64(argv[2]);
    auto seek = _wtoi64(argv[3]);
    bool exact = _wtoi(argv[4]) != 0;
    auto width = _wtoi(argv[5]);
    auto height = _wtoi(argv[6]);
    if (target < 0 || seek < 0 || width < 2 || width > preview_width ||
        height < 2 || height > preview_height || _setmode(_fileno(stdout), _O_BINARY) == -1) {
        return 1;
    }
    if (FAILED(CoInitializeEx(nullptr, COINIT_MULTITHREADED))) return 1;
    bool ok = false;
    if (SUCCEEDED(MFStartup(MF_VERSION))) {
        ok = preview(argv[1], target, seek, exact, width, height);
        MFShutdown();
    }
    CoUninitialize();
    return ok ? 0 : 1;
}
