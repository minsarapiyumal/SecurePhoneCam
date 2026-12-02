#pragma once
#include <cstdint>

namespace SecurePhoneCam {

constexpr wchar_t SHM_NAME[] = L"Local\\SecurePhoneCam_Shm_v1";
constexpr uint32_t SHM_MAGIC = 0x53504331; // "SPC1"
constexpr uint32_t SHM_VERSION = 1;
constexpr uint32_t FRAME_WIDTH = 1280;
constexpr uint32_t FRAME_HEIGHT = 720;
constexpr uint32_t FRAME_FPS = 30;
constexpr uint32_t FRAME_CHANNELS = 3; // BGR24 (DirectShow RGB24 bottom-up)
constexpr uint32_t FRAME_STRIDE = FRAME_WIDTH * FRAME_CHANNELS;
constexpr uint32_t FRAME_BYTES = FRAME_STRIDE * FRAME_HEIGHT;

#pragma pack(push, 1)
struct SharedFrameBuffer {
    uint32_t magic;       // SHM_MAGIC
    uint32_t version;     // SHM_VERSION
    uint32_t width;       // 1280
    uint32_t height;      // 720
    volatile uint32_t seq;// Incremented by writer on every completed frame
    volatile uint32_t active; // 1 = live phone stream, 0 = standby
    uint8_t pixels[FRAME_BYTES]; // BGR24 bottom-up for DirectShow
};
#pragma pack(pop)

} // namespace SecurePhoneCam
