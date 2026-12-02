// SecurePhoneCamDriver.cpp
// Standalone Windows DirectShow Virtual Camera Filter (NO OBS required).
// Registers as "SecurePhoneCam" under CLSID_VideoInputDeviceCategory so Zoom,
// Google Meet, Teams, and browsers detect it natively.
// Reads 1280x720 BGR24 frames from User-Only Shared Memory (Local\SecurePhoneCam_Shm_v1).

#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#include <dshow.h>
#include <initguid.h>
#include <atomic>
#include <chrono>
#include <cstdint>
#include <cstring>
#include <mutex>
#include <thread>
#include "SharedFrame.h"

using namespace SecurePhoneCam;

// Unique CLSID for SecurePhoneCam: {7E3A4C91-8F4B-4D1A-9A2E-5C8B7D1F3E6A}
DEFINE_GUID(CLSID_SecurePhoneCam,
    0x7e3a4c91, 0x8f4b, 0x4d1a, 0x9a, 0x2e, 0x5c, 0x8b, 0x7d, 0x1f, 0x3e, 0x6a);

static HMODULE g_hModule = nullptr;
static std::atomic<long> g_dllRefCount{0};
static constexpr wchar_t FILTER_NAME[] = L"SecurePhoneCam";
static constexpr wchar_t PIN_NAME[] = L"Capture";

// Helper: populate an AM_MEDIA_TYPE for 1280x720 RGB24 @ 30fps
static HRESULT InitVideoMediaType(AM_MEDIA_TYPE* pmt) {
    if (!pmt) return E_POINTER;
    ZeroMemory(pmt, sizeof(AM_MEDIA_TYPE));
    auto* pvi = static_cast<VIDEOINFOHEADER*>(CoTaskMemAlloc(sizeof(VIDEOINFOHEADER)));
    if (!pvi) return E_OUTOFMEMORY;
    ZeroMemory(pvi, sizeof(VIDEOINFOHEADER));

    pvi->AvgTimePerFrame = 10000000LL / FRAME_FPS; // 333333 (100ns units)
    pvi->dwBitRate = FRAME_BYTES * FRAME_FPS * 8;
    pvi->bmiHeader.biSize = sizeof(BITMAPINFOHEADER);
    pvi->bmiHeader.biWidth = static_cast<LONG>(FRAME_WIDTH);
    pvi->bmiHeader.biHeight = static_cast<LONG>(FRAME_HEIGHT); // bottom-up BGR24
    pvi->bmiHeader.biPlanes = 1;
    pvi->bmiHeader.biBitCount = 24;
    pvi->bmiHeader.biCompression = BI_RGB;
    pvi->bmiHeader.biSizeImage = FRAME_BYTES;

    pmt->majortype = MEDIATYPE_Video;
    pmt->subtype = MEDIASUBTYPE_RGB24;
    pmt->bFixedSizeSamples = TRUE;
    pmt->bTemporalCompression = FALSE;
    pmt->lSampleSize = FRAME_BYTES;
    pmt->formattype = FORMAT_VideoInfo;
    pmt->cbFormat = sizeof(VIDEOINFOHEADER);
    pmt->pbFormat = reinterpret_cast<BYTE*>(pvi);
    return S_OK;
}

static void FreeMediaTypeFields(AM_MEDIA_TYPE& mt) {
    if (mt.cbFormat != 0 && mt.pbFormat) {
        CoTaskMemFree(mt.pbFormat);
        mt.cbFormat = 0;
        mt.pbFormat = nullptr;
    }
    if (mt.pUnk) {
        mt.pUnk->Release();
        mt.pUnk = nullptr;
    }
}

static HRESULT CopyMediaTypeFields(AM_MEDIA_TYPE* dst, const AM_MEDIA_TYPE* src) {
    if (!dst || !src) return E_POINTER;
    *dst = *src;
    if (src->cbFormat != 0 && src->pbFormat) {
        dst->pbFormat = static_cast<BYTE*>(CoTaskMemAlloc(src->cbFormat));
        if (!dst->pbFormat) return E_OUTOFMEMORY;
        std::memcpy(dst->pbFormat, src->pbFormat, src->cbFormat);
    }
    if (dst->pUnk) dst->pUnk->AddRef();
    return S_OK;
}

// Forward declarations
class SecureCamFilter;

// ---------------------------------------------------------------------------
// IEnumMediaTypes
// ---------------------------------------------------------------------------
class SingleMediaTypeEnum : public IEnumMediaTypes {
    std::atomic<long> m_ref{1};
    ULONG m_pos{0};
public:
    SingleMediaTypeEnum(ULONG pos = 0) : m_pos(pos) { g_dllRefCount++; }
    ~SingleMediaTypeEnum() { g_dllRefCount--; }

    STDMETHODIMP QueryInterface(REFIID riid, void** ppv) override {
        if (!ppv) return E_POINTER;
        if (riid == IID_IUnknown || riid == IID_IEnumMediaTypes) {
            *ppv = static_cast<IEnumMediaTypes*>(this);
            AddRef();
            return S_OK;
        }
        *ppv = nullptr;
        return E_NOINTERFACE;
    }
    STDMETHODIMP_(ULONG) AddRef() override { return ++m_ref; }
    STDMETHODIMP_(ULONG) Release() override {
        ULONG r = --m_ref;
        if (r == 0) delete this;
        return r;
    }
    STDMETHODIMP Next(ULONG cMediaTypes, AM_MEDIA_TYPE** ppMediaTypes, ULONG* pcFetched) override {
        if (!ppMediaTypes) return E_POINTER;
        ULONG fetched = 0;
        if (m_pos == 0 && cMediaTypes > 0) {
            auto* pmt = static_cast<AM_MEDIA_TYPE*>(CoTaskMemAlloc(sizeof(AM_MEDIA_TYPE)));
            if (!pmt) return E_OUTOFMEMORY;
            HRESULT hr = InitVideoMediaType(pmt);
            if (FAILED(hr)) { CoTaskMemFree(pmt); return hr; }
            ppMediaTypes[0] = pmt;
            m_pos = 1;
            fetched = 1;
        }
        if (pcFetched) *pcFetched = fetched;
        return (fetched == cMediaTypes) ? S_OK : S_FALSE;
    }
    STDMETHODIMP Skip(ULONG cMediaTypes) override {
        m_pos += cMediaTypes;
        return (m_pos <= 1) ? S_OK : S_FALSE;
    }
    STDMETHODIMP Reset() override { m_pos = 0; return S_OK; }
    STDMETHODIMP Clone(IEnumMediaTypes** ppEnum) override {
        if (!ppEnum) return E_POINTER;
        *ppEnum = new SingleMediaTypeEnum(m_pos);
        return S_OK;
    }
};

// ---------------------------------------------------------------------------
// Output Capture Pin (IPin + IAMStreamConfig + IKsPropertySet)
// ---------------------------------------------------------------------------
class SecureCamPin : public IPin, public IAMStreamConfig, public IKsPropertySet {
    std::atomic<long> m_ref{1};
    SecureCamFilter* m_filter;
    std::mutex m_mtx;
    IPin* m_connected{nullptr};
    IMemInputPin* m_memInput{nullptr};
    IMemAllocator* m_allocator{nullptr};
    AM_MEDIA_TYPE m_mt{};
    std::atomic<bool> m_running{false};
    std::thread m_worker;

    void FillStandbyFrame(BYTE* dst) {
        // Dark slate background (#161B26 in BGR24)
        for (uint32_t i = 0; i < FRAME_WIDTH * FRAME_HEIGHT; ++i) {
            dst[i * 3 + 0] = 0x26; // B
            dst[i * 3 + 1] = 0x1B; // G
            dst[i * 3 + 2] = 0x16; // R
        }
        // Subtle centered accent bar indicating standby mode
        uint32_t barH = 10, barW = 240;
        uint32_t y0 = (FRAME_HEIGHT - barH) / 2;
        uint32_t x0 = (FRAME_WIDTH - barW) / 2;
        for (uint32_t y = y0; y < y0 + barH; ++y) {
            BYTE* row = dst + y * FRAME_STRIDE + x0 * 3;
            for (uint32_t x = 0; x < barW; ++x) {
                row[x * 3 + 0] = 0xEB; // B (#2563EB)
                row[x * 3 + 1] = 0x63; // G
                row[x * 3 + 2] = 0x25; // R
            }
        }
    }

    void StreamLoop() {
        HANDLE hMap = nullptr;
        const SharedFrameBuffer* shm = nullptr;
        const REFERENCE_TIME frameDuration = 10000000LL / FRAME_FPS;
        int64_t frameIndex = 0;
        auto nextTick = std::chrono::steady_clock::now();

        while (m_running.load()) {
            // Try opening user-only shared memory created by SecurePhoneCam Desktop App
            if (!shm) {
                hMap = OpenFileMappingW(FILE_MAP_READ, FALSE, SHM_NAME);
                if (hMap) {
                    shm = static_cast<const SharedFrameBuffer*>(
                        MapViewOfFile(hMap, FILE_MAP_READ, 0, 0, sizeof(SharedFrameBuffer)));
                    if (!shm) {
                        CloseHandle(hMap);
                        hMap = nullptr;
                    }
                }
            }

            IMemAllocator* alloc = nullptr;
            IMemInputPin* input = nullptr;
            {
                std::lock_guard<std::mutex> lk(m_mtx);
                if (m_allocator && m_memInput) {
                    alloc = m_allocator; alloc->AddRef();
                    input = m_memInput;  input->AddRef();
                }
            }

            if (alloc && input) {
                IMediaSample* sample = nullptr;
                if (SUCCEEDED(alloc->GetBuffer(&sample, nullptr, nullptr, 0)) && sample) {
                    BYTE* buf = nullptr;
                    if (SUCCEEDED(sample->GetPointer(&buf)) && buf &&
                        sample->GetSize() >= static_cast<long>(FRAME_BYTES)) {
                        if (shm && shm->magic == SHM_MAGIC && shm->version == SHM_VERSION &&
                            shm->width == FRAME_WIDTH && shm->height == FRAME_HEIGHT &&
                            shm->active == 1) {
                            std::memcpy(buf, shm->pixels, FRAME_BYTES);
                        } else {
                            FillStandbyFrame(buf);
                        }
                        sample->SetActualDataLength(FRAME_BYTES);
                        REFERENCE_TIME tStart = frameIndex * frameDuration;
                        REFERENCE_TIME tEnd = tStart + frameDuration;
                        sample->SetTime(&tStart, &tEnd);
                        sample->SetSyncPoint(TRUE);
                        input->Receive(sample);
                        frameIndex++;
                    }
                    sample->Release();
                }
                alloc->Release();
                input->Release();
            }

            nextTick += std::chrono::microseconds(1000000 / FRAME_FPS);
            std::this_thread::sleep_until(nextTick);
        }

        if (shm) UnmapViewOfFile(shm);
        if (hMap) CloseHandle(hMap);
    }

public:
    explicit SecureCamPin(SecureCamFilter* filter) : m_filter(filter) {
        g_dllRefCount++;
        InitVideoMediaType(&m_mt);
    }
    ~SecureCamPin() {
        StopStreaming();
        Disconnect();
        FreeMediaTypeFields(m_mt);
        g_dllRefCount--;
    }

    void StartStreaming() {
        if (m_running.exchange(true)) return;
        {
            std::lock_guard<std::mutex> lk(m_mtx);
            if (m_allocator) m_allocator->Commit();
        }
        m_worker = std::thread(&SecureCamPin::StreamLoop, this);
    }

    void StopStreaming() {
        if (!m_running.exchange(false)) return;
        if (m_worker.joinable()) m_worker.join();
        std::lock_guard<std::mutex> lk(m_mtx);
        if (m_allocator) m_allocator->Decommit();
    }

    // IUnknown
    STDMETHODIMP QueryInterface(REFIID riid, void** ppv) override {
        if (!ppv) return E_POINTER;
        if (riid == IID_IUnknown || riid == IID_IPin) {
            *ppv = static_cast<IPin*>(this);
        } else if (riid == IID_IAMStreamConfig) {
            *ppv = static_cast<IAMStreamConfig*>(this);
        } else if (riid == IID_IKsPropertySet) {
            *ppv = static_cast<IKsPropertySet*>(this);
        } else {
            *ppv = nullptr;
            return E_NOINTERFACE;
        }
        AddRef();
        return S_OK;
    }
    STDMETHODIMP_(ULONG) AddRef() override { return ++m_ref; }
    STDMETHODIMP_(ULONG) Release() override {
        ULONG r = --m_ref;
        if (r == 0) delete this;
        return r;
    }

    // IPin
    STDMETHODIMP Connect(IPin* pReceivePin, const AM_MEDIA_TYPE* pmt) override {
        if (!pReceivePin) return E_POINTER;
        std::lock_guard<std::mutex> lk(m_mtx);
        if (m_connected) return VFW_E_ALREADY_CONNECTED;
        if (pmt && FAILED(QueryAccept(pmt))) return VFW_E_TYPE_NOT_ACCEPTED;

        HRESULT hr = pReceivePin->ReceiveConnection(this, &m_mt);
        if (FAILED(hr)) return hr;

        IMemInputPin* memIn = nullptr;
        hr = pReceivePin->QueryInterface(IID_IMemInputPin, reinterpret_cast<void**>(&memIn));
        if (FAILED(hr)) {
            pReceivePin->Disconnect();
            return hr;
        }

        IMemAllocator* alloc = nullptr;
        hr = memIn->GetAllocator(&alloc);
        if (FAILED(hr) || !alloc) {
            hr = CoCreateInstance(CLSID_MemoryAllocator, nullptr, CLSCTX_INPROC_SERVER,
                                  IID_IMemAllocator, reinterpret_cast<void**>(&alloc));
        }
        if (FAILED(hr) || !alloc) {
            memIn->Release();
            pReceivePin->Disconnect();
            return hr;
        }

        ALLOCATOR_PROPERTIES req{}, actual{};
        req.cBuffers = 2;
        req.cbBuffer = FRAME_BYTES;
        req.cbAlign = 1;
        req.cbPrefix = 0;
        hr = alloc->SetProperties(&req, &actual);
        if (SUCCEEDED(hr)) hr = memIn->NotifyAllocator(alloc, FALSE);

        if (FAILED(hr)) {
            alloc->Release();
            memIn->Release();
            pReceivePin->Disconnect();
            return hr;
        }

        m_connected = pReceivePin;
        m_connected->AddRef();
        m_memInput = memIn;
        m_allocator = alloc;
        return S_OK;
    }

    STDMETHODIMP ReceiveConnection(IPin*, const AM_MEDIA_TYPE*) override { return E_UNEXPECTED; }

    STDMETHODIMP Disconnect() override {
        StopStreaming();
        std::lock_guard<std::mutex> lk(m_mtx);
        if (m_allocator) { m_allocator->Release(); m_allocator = nullptr; }
        if (m_memInput)  { m_memInput->Release();  m_memInput = nullptr; }
        if (m_connected) { m_connected->Release(); m_connected = nullptr; }
        return S_OK;
    }

    STDMETHODIMP ConnectedTo(IPin** pPin) override {
        if (!pPin) return E_POINTER;
        std::lock_guard<std::mutex> lk(m_mtx);
        if (!m_connected) { *pPin = nullptr; return VFW_E_NOT_CONNECTED; }
        *pPin = m_connected;
        m_connected->AddRef();
        return S_OK;
    }

    STDMETHODIMP ConnectionMediaType(AM_MEDIA_TYPE* pmt) override {
        if (!pmt) return E_POINTER;
        std::lock_guard<std::mutex> lk(m_mtx);
        if (!m_connected) return VFW_E_NOT_CONNECTED;
        return CopyMediaTypeFields(pmt, &m_mt);
    }

    STDMETHODIMP QueryPinInfo(PIN_INFO* pInfo) override;
    STDMETHODIMP QueryDirection(PIN_DIRECTION* pPinDir) override {
        if (!pPinDir) return E_POINTER;
        *pPinDir = PINDIR_OUTPUT;
        return S_OK;
    }
    STDMETHODIMP QueryId(LPWSTR* Id) override {
        if (!Id) return E_POINTER;
        size_t bytes = (wcslen(PIN_NAME) + 1) * sizeof(wchar_t);
        *Id = static_cast<LPWSTR>(CoTaskMemAlloc(bytes));
        if (!*Id) return E_OUTOFMEMORY;
        std::memcpy(*Id, PIN_NAME, bytes);
        return S_OK;
    }
    STDMETHODIMP QueryAccept(const AM_MEDIA_TYPE* pmt) override {
        if (!pmt) return E_POINTER;
        if (pmt->majortype != MEDIATYPE_Video) return S_FALSE;
        if (pmt->subtype != MEDIASUBTYPE_RGB24 && pmt->subtype != GUID_NULL) return S_FALSE;
        return S_OK;
    }
    STDMETHODIMP EnumMediaTypes(IEnumMediaTypes** ppEnum) override {
        if (!ppEnum) return E_POINTER;
        *ppEnum = new SingleMediaTypeEnum();
        return S_OK;
    }
    STDMETHODIMP QueryInternalConnections(IPin**, ULONG*) override { return E_NOTIMPL; }
    STDMETHODIMP EndOfStream() override { return S_OK; }
    STDMETHODIMP BeginFlush() override { return S_OK; }
    STDMETHODIMP EndFlush() override { return S_OK; }
    STDMETHODIMP NewSegment(REFERENCE_TIME, REFERENCE_TIME, double) override { return S_OK; }

    // IAMStreamConfig
    STDMETHODIMP SetFormat(AM_MEDIA_TYPE* pmt) override {
        if (!pmt) return E_POINTER;
        return (QueryAccept(pmt) == S_OK) ? S_OK : VFW_E_TYPE_NOT_ACCEPTED;
    }
    STDMETHODIMP GetFormat(AM_MEDIA_TYPE** ppmt) override {
        if (!ppmt) return E_POINTER;
        *ppmt = static_cast<AM_MEDIA_TYPE*>(CoTaskMemAlloc(sizeof(AM_MEDIA_TYPE)));
        if (!*ppmt) return E_OUTOFMEMORY;
        return CopyMediaTypeFields(*ppmt, &m_mt);
    }
    STDMETHODIMP GetNumberOfCapabilities(int* piCount, int* piSize) override {
        if (!piCount || !piSize) return E_POINTER;
        *piCount = 1;
        *piSize = sizeof(VIDEO_STREAM_CONFIG_CAPS);
        return S_OK;
    }
    STDMETHODIMP GetStreamCaps(int iIndex, AM_MEDIA_TYPE** ppmt, BYTE* pSCC) override {
        if (iIndex != 0) return S_FALSE;
        if (!ppmt || !pSCC) return E_POINTER;
        HRESULT hr = GetFormat(ppmt);
        if (FAILED(hr)) return hr;
        auto* caps = reinterpret_cast<VIDEO_STREAM_CONFIG_CAPS*>(pSCC);
        ZeroMemory(caps, sizeof(VIDEO_STREAM_CONFIG_CAPS));
        caps->guid = FORMAT_VideoInfo;
        caps->VideoStandard = AnalogVideo_None;
        caps->InputSize = { static_cast<LONG>(FRAME_WIDTH), static_cast<LONG>(FRAME_HEIGHT) };
        caps->MinCroppingSize = caps->InputSize;
        caps->MaxCroppingSize = caps->InputSize;
        caps->MinOutputSize = caps->InputSize;
        caps->MaxOutputSize = caps->InputSize;
        caps->MinFrameInterval = 10000000LL / FRAME_FPS;
        caps->MaxFrameInterval = 10000000LL / FRAME_FPS;
        caps->MinBitsPerSecond = FRAME_BYTES * FRAME_FPS * 8;
        caps->MaxBitsPerSecond = FRAME_BYTES * FRAME_FPS * 8;
        return S_OK;
    }

    // IKsPropertySet (Advertises PIN_CATEGORY_CAPTURE to Zoom/Teams/Chrome)
    STDMETHODIMP Set(REFGUID, DWORD, LPVOID, DWORD, LPVOID, DWORD) override { return E_NOTIMPL; }
    STDMETHODIMP Get(REFGUID guidPropSet, DWORD dwPropID, LPVOID, DWORD,
                     LPVOID pPropData, DWORD cbPropData, DWORD* pcbReturned) override {
        if (guidPropSet != AMPROPSETID_Pin || dwPropID != AMPROPERTY_PIN_CATEGORY)
            return E_PROP_SET_UNSUPPORTED;
        if (pcbReturned) *pcbReturned = sizeof(GUID);
        if (!pPropData) return S_OK;
        if (cbPropData < sizeof(GUID)) return E_UNEXPECTED;
        *static_cast<GUID*>(pPropData) = PIN_CATEGORY_CAPTURE;
        return S_OK;
    }
    STDMETHODIMP QuerySupported(REFGUID guidPropSet, DWORD dwPropID, DWORD* pTypeSupport) override {
        if (guidPropSet != AMPROPSETID_Pin || dwPropID != AMPROPERTY_PIN_CATEGORY)
            return E_PROP_SET_UNSUPPORTED;
        if (pTypeSupport) *pTypeSupport = KSPROPERTY_SUPPORT_GET;
        return S_OK;
    }
};

// ---------------------------------------------------------------------------
// IEnumPins
// ---------------------------------------------------------------------------
class SinglePinEnum : public IEnumPins {
    std::atomic<long> m_ref{1};
    IPin* m_pin;
    ULONG m_pos{0};
public:
    SinglePinEnum(IPin* pin, ULONG pos = 0) : m_pin(pin), m_pos(pos) {
        g_dllRefCount++;
        if (m_pin) m_pin->AddRef();
    }
    ~SinglePinEnum() {
        if (m_pin) m_pin->Release();
        g_dllRefCount--;
    }
    STDMETHODIMP QueryInterface(REFIID riid, void** ppv) override {
        if (!ppv) return E_POINTER;
        if (riid == IID_IUnknown || riid == IID_IEnumPins) {
            *ppv = static_cast<IEnumPins*>(this);
            AddRef();
            return S_OK;
        }
        *ppv = nullptr;
        return E_NOINTERFACE;
    }
    STDMETHODIMP_(ULONG) AddRef() override { return ++m_ref; }
    STDMETHODIMP_(ULONG) Release() override {
        ULONG r = --m_ref;
        if (r == 0) delete this;
        return r;
    }
    STDMETHODIMP Next(ULONG cPins, IPin** ppPins, ULONG* pcFetched) override {
        if (!ppPins) return E_POINTER;
        ULONG fetched = 0;
        if (m_pos == 0 && cPins > 0 && m_pin) {
            ppPins[0] = m_pin;
            m_pin->AddRef();
            m_pos = 1;
            fetched = 1;
        }
        if (pcFetched) *pcFetched = fetched;
        return (fetched == cPins) ? S_OK : S_FALSE;
    }
    STDMETHODIMP Skip(ULONG cPins) override {
        m_pos += cPins;
        return (m_pos <= 1) ? S_OK : S_FALSE;
    }
    STDMETHODIMP Reset() override { m_pos = 0; return S_OK; }
    STDMETHODIMP Clone(IEnumPins** ppEnum) override {
        if (!ppEnum) return E_POINTER;
        *ppEnum = new SinglePinEnum(m_pin, m_pos);
        return S_OK;
    }
};

// ---------------------------------------------------------------------------
// SecureCamFilter (IBaseFilter + IAMFilterMiscFlags)
// ---------------------------------------------------------------------------
class SecureCamFilter : public IBaseFilter, public IAMFilterMiscFlags {
    std::atomic<long> m_ref{1};
    FILTER_STATE m_state{State_Stopped};
    IFilterGraph* m_graph{nullptr};
    IReferenceClock* m_clock{nullptr};
    wchar_t m_name[128]{};
    SecureCamPin* m_pin{nullptr};
public:
    SecureCamFilter() {
        g_dllRefCount++;
        wcscpy_s(m_name, FILTER_NAME);
        m_pin = new SecureCamPin(this);
    }
    ~SecureCamFilter() {
        if (m_pin) m_pin->Release();
        if (m_clock) m_clock->Release();
        g_dllRefCount--;
    }

    STDMETHODIMP QueryInterface(REFIID riid, void** ppv) override {
        if (!ppv) return E_POINTER;
        if (riid == IID_IUnknown || riid == IID_IPersist ||
            riid == IID_IMediaFilter || riid == IID_IBaseFilter) {
            *ppv = static_cast<IBaseFilter*>(this);
        } else if (riid == IID_IAMFilterMiscFlags) {
            *ppv = static_cast<IAMFilterMiscFlags*>(this);
        } else {
            *ppv = nullptr;
            return E_NOINTERFACE;
        }
        AddRef();
        return S_OK;
    }
    STDMETHODIMP_(ULONG) AddRef() override { return ++m_ref; }
    STDMETHODIMP_(ULONG) Release() override {
        ULONG r = --m_ref;
        if (r == 0) delete this;
        return r;
    }

    // IPersist
    STDMETHODIMP GetClassID(CLSID* pClassID) override {
        if (!pClassID) return E_POINTER;
        *pClassID = CLSID_SecurePhoneCam;
        return S_OK;
    }

    // IMediaFilter
    STDMETHODIMP Stop() override {
        m_state = State_Stopped;
        m_pin->StopStreaming();
        return S_OK;
    }
    STDMETHODIMP Pause() override {
        m_state = State_Paused;
        return S_OK;
    }
    STDMETHODIMP Run(REFERENCE_TIME) override {
        m_state = State_Running;
        m_pin->StartStreaming();
        return S_OK;
    }
    STDMETHODIMP GetState(DWORD, FILTER_STATE* State) override {
        if (!State) return E_POINTER;
        *State = m_state;
        return S_OK;
    }
    STDMETHODIMP SetSyncSource(IReferenceClock* pClock) override {
        if (m_clock) m_clock->Release();
        m_clock = pClock;
        if (m_clock) m_clock->AddRef();
        return S_OK;
    }
    STDMETHODIMP GetSyncSource(IReferenceClock** pClock) override {
        if (!pClock) return E_POINTER;
        *pClock = m_clock;
        if (m_clock) m_clock->AddRef();
        return S_OK;
    }

    // IBaseFilter
    STDMETHODIMP EnumPins(IEnumPins** ppEnum) override {
        if (!ppEnum) return E_POINTER;
        *ppEnum = new SinglePinEnum(m_pin);
        return S_OK;
    }
    STDMETHODIMP FindPin(LPCWSTR Id, IPin** ppPin) override {
        if (!ppPin) return E_POINTER;
        if (Id && wcscmp(Id, PIN_NAME) == 0) {
            *ppPin = m_pin;
            m_pin->AddRef();
            return S_OK;
        }
        *ppPin = nullptr;
        return VFW_E_NOT_FOUND;
    }
    STDMETHODIMP QueryFilterInfo(FILTER_INFO* pInfo) override {
        if (!pInfo) return E_POINTER;
        wcscpy_s(pInfo->achName, m_name);
        pInfo->pGraph = m_graph;
        if (m_graph) m_graph->AddRef();
        return S_OK;
    }
    STDMETHODIMP JoinFilterGraph(IFilterGraph* pGraph, LPCWSTR pName) override {
        m_graph = pGraph;
        if (pName) wcscpy_s(m_name, pName);
        return S_OK;
    }
    STDMETHODIMP QueryVendorInfo(LPWSTR* pVendorInfo) override {
        if (!pVendorInfo) return E_POINTER;
        const wchar_t* v = L"SecurePhoneCam Local Virtual Camera";
        size_t bytes = (wcslen(v) + 1) * sizeof(wchar_t);
        *pVendorInfo = static_cast<LPWSTR>(CoTaskMemAlloc(bytes));
        if (!*pVendorInfo) return E_OUTOFMEMORY;
        std::memcpy(*pVendorInfo, v, bytes);
        return S_OK;
    }

    // IAMFilterMiscFlags
    STDMETHODIMP_(ULONG) GetMiscFlags() override {
        return AM_FILTER_MISC_FLAGS_IS_SOURCE;
    }
};

STDMETHODIMP SecureCamPin::QueryPinInfo(PIN_INFO* pInfo) {
    if (!pInfo) return E_POINTER;
    pInfo->pFilter = m_filter;
    if (m_filter) m_filter->AddRef();
    pInfo->dir = PINDIR_OUTPUT;
    wcscpy_s(pInfo->achName, PIN_NAME);
    return S_OK;
}

// ---------------------------------------------------------------------------
// IClassFactory & DLL Exports
// ---------------------------------------------------------------------------
class SecureCamFactory : public IClassFactory {
    std::atomic<long> m_ref{1};
public:
    SecureCamFactory() { g_dllRefCount++; }
    ~SecureCamFactory() { g_dllRefCount--; }

    STDMETHODIMP QueryInterface(REFIID riid, void** ppv) override {
        if (!ppv) return E_POINTER;
        if (riid == IID_IUnknown || riid == IID_IClassFactory) {
            *ppv = static_cast<IClassFactory*>(this);
            AddRef();
            return S_OK;
        }
        *ppv = nullptr;
        return E_NOINTERFACE;
    }
    STDMETHODIMP_(ULONG) AddRef() override { return ++m_ref; }
    STDMETHODIMP_(ULONG) Release() override {
        ULONG r = --m_ref;
        if (r == 0) delete this;
        return r;
    }
    STDMETHODIMP CreateInstance(IUnknown* pUnkOuter, REFIID riid, void** ppv) override {
        if (pUnkOuter) return CLASS_E_NOAGGREGATION;
        auto* filter = new SecureCamFilter();
        HRESULT hr = filter->QueryInterface(riid, ppv);
        filter->Release();
        return hr;
    }
    STDMETHODIMP LockServer(BOOL fLock) override {
        if (fLock) g_dllRefCount++; else g_dllRefCount--;
        return S_OK;
    }
};

BOOL APIENTRY DllMain(HMODULE hModule, DWORD reason, LPVOID) {
    if (reason == DLL_PROCESS_ATTACH) {
        g_hModule = hModule;
        DisableThreadLibraryCalls(hModule);
    }
    return TRUE;
}

STDAPI DllCanUnloadNow() {
    return (g_dllRefCount.load() == 0) ? S_OK : S_FALSE;
}

STDAPI DllGetClassObject(REFCLSID rclsid, REFIID riid, LPVOID* ppv) {
    if (rclsid != CLSID_SecurePhoneCam) return CLASS_E_CLASSNOTAVAILABLE;
    auto* factory = new SecureCamFactory();
    HRESULT hr = factory->QueryInterface(riid, ppv);
    factory->Release();
    return hr;
}

STDAPI DllRegisterServer() {
    wchar_t clsidStr[64]{};
    StringFromGUID2(CLSID_SecurePhoneCam, clsidStr, 64);

    wchar_t dllPath[MAX_PATH]{};
    GetModuleFileNameW(g_hModule, dllPath, MAX_PATH);

    wchar_t keyPath[256]{};
    swprintf_s(keyPath, L"CLSID\\%s", clsidStr);
    HKEY hKey = nullptr;
    if (RegCreateKeyExW(HKEY_CLASSES_ROOT, keyPath, 0, nullptr, 0, KEY_WRITE, nullptr, &hKey, nullptr) != ERROR_SUCCESS)
        return E_ACCESSDENIED;
    RegSetValueExW(hKey, nullptr, 0, REG_SZ, reinterpret_cast<const BYTE*>(FILTER_NAME),
                   static_cast<DWORD>((wcslen(FILTER_NAME) + 1) * sizeof(wchar_t)));

    HKEY hInproc = nullptr;
    if (RegCreateKeyExW(hKey, L"InprocServer32", 0, nullptr, 0, KEY_WRITE, nullptr, &hInproc, nullptr) == ERROR_SUCCESS) {
        RegSetValueExW(hInproc, nullptr, 0, REG_SZ, reinterpret_cast<const BYTE*>(dllPath),
                       static_cast<DWORD>((wcslen(dllPath) + 1) * sizeof(wchar_t)));
        const wchar_t* model = L"Both";
        RegSetValueExW(hInproc, L"ThreadingModel", 0, REG_SZ, reinterpret_cast<const BYTE*>(model),
                       static_cast<DWORD>((wcslen(model) + 1) * sizeof(wchar_t)));
        RegCloseKey(hInproc);
    }
    RegCloseKey(hKey);

    CoInitialize(nullptr);
    IFilterMapper2* fm2 = nullptr;
    HRESULT hr = CoCreateInstance(CLSID_FilterMapper2, nullptr, CLSCTX_INPROC_SERVER,
                                  IID_IFilterMapper2, reinterpret_cast<void**>(&fm2));
    if (SUCCEEDED(hr) && fm2) {
        REGPINTYPES pinTypes = { &MEDIATYPE_Video, &MEDIASUBTYPE_RGB24 };
        REGFILTERPINS2 pinReg{};
        pinReg.dwFlags = REG_PINFLAG_B_OUTPUT;
        pinReg.cInstances = 1;
        pinReg.nMediaTypes = 1;
        pinReg.lpMediaType = &pinTypes;
        pinReg.clsPinCategory = &PIN_CATEGORY_CAPTURE;

        REGFILTER2 rf2{};
        rf2.dwVersion = 2;
        rf2.dwMerit = MERIT_DO_NOT_USE;
        rf2.cPins2 = 1;
        rf2.rgPins2 = &pinReg;

        hr = fm2->RegisterFilter(CLSID_SecurePhoneCam, FILTER_NAME, nullptr,
                                 &CLSID_VideoInputDeviceCategory, nullptr, &rf2);
        fm2->Release();
    }
    CoUninitialize();
    return hr;
}

STDAPI DllUnregisterServer() {
    CoInitialize(nullptr);
    IFilterMapper2* fm2 = nullptr;
    if (SUCCEEDED(CoCreateInstance(CLSID_FilterMapper2, nullptr, CLSCTX_INPROC_SERVER,
                                   IID_IFilterMapper2, reinterpret_cast<void**>(&fm2))) && fm2) {
        fm2->UnregisterFilter(&CLSID_VideoInputDeviceCategory, nullptr, CLSID_SecurePhoneCam);
        fm2->Release();
    }
    CoUninitialize();

    wchar_t clsidStr[64]{};
    StringFromGUID2(CLSID_SecurePhoneCam, clsidStr, 64);
    wchar_t keyPath[256]{};
    swprintf_s(keyPath, L"CLSID\\%s", clsidStr);
    RegDeleteTreeW(HKEY_CLASSES_ROOT, keyPath);
    return S_OK;
}
