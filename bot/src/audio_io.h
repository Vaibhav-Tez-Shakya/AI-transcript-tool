// Audio in and out for the Cruz Scribe bridge.
//  - CAudioOut plays queued PCM into the meeting through the SDK's virtual microphone.
//  - CAudioIn receives the meeting's mixed audio and sends it to Python.
//    It also detects barge-in: a person talking over playback stops it.
#pragma once

#include <windows.h>
#include <atomic>
#include <cmath>
#include <deque>
#include <mutex>
#include <string>
#include <thread>
#include <vector>

#include "base64.h"
#include "zoom_sdk_raw_data_def.h"  // full definition of AudioRawData
#include "rawdata/zoom_rawdata_api.h"
#include "rawdata/rawdata_audio_helper_interface.h"

// Sends one JSON line to the Python client. Defined in main.cpp.
void SendToPython(const std::string& json);

class CAudioOut : public ZOOM_SDK_NAMESPACE::IZoomSDKVirtualAudioMicEvent
{
public:
    static const int kRate = 32000;             // samples per second sent to the meeting
    static const int kChunk = kRate / 100;      // 10 ms of audio per send

    CAudioOut() : m_sender(nullptr), m_running(false), m_startTick(0) {}

    void onMicInitialize(ZOOM_SDK_NAMESPACE::IZoomSDKAudioRawDataSender* pSender) override
    {
        std::lock_guard<std::mutex> lock(m_mutex);
        m_sender = pSender;
    }

    void onMicStartSend() override
    {
        if (m_running.exchange(true))
            return;
        std::thread(&CAudioOut::SendLoop, this).detach();
    }

    void onMicStopSend() override { m_running = false; }

    void onMicUninitialized() override
    {
        m_running = false;
        std::lock_guard<std::mutex> lock(m_mutex);
        m_sender = nullptr;
    }

    // Queues samples to play after anything already queued.
    void Enqueue(const std::vector<short>& pcm)
    {
        std::lock_guard<std::mutex> lock(m_mutex);
        if (m_samples.empty())
            m_startTick = GetTickCount();
        m_samples.insert(m_samples.end(), pcm.begin(), pcm.end());
    }

    // Stops playback and drops everything queued.
    void Clear()
    {
        std::lock_guard<std::mutex> lock(m_mutex);
        m_samples.clear();
    }

    bool IsPlaying()
    {
        std::lock_guard<std::mutex> lock(m_mutex);
        return !m_samples.empty();
    }

    // Milliseconds since playback started, so the bridge can ignore its own voice briefly at the start.
    DWORD MsSincePlaybackStart()
    {
        std::lock_guard<std::mutex> lock(m_mutex);
        return GetTickCount() - m_startTick;
    }

private:
    // Sends 10 ms at a time. Silence is sent when nothing is queued, so the stream stays continuous.
    void SendLoop()
    {
        std::vector<short> chunk(kChunk, 0);
        while (m_running) {
            ZOOM_SDK_NAMESPACE::IZoomSDKAudioRawDataSender* sender = nullptr;
            size_t count = 0;
            {
                std::lock_guard<std::mutex> lock(m_mutex);
                sender = m_sender;
                count = (m_samples.size() < (size_t)kChunk) ? m_samples.size() : (size_t)kChunk;
                for (size_t i = 0; i < count; ++i)
                    chunk[i] = m_samples[i];
            }
            for (size_t i = count; i < (size_t)kChunk; ++i)
                chunk[i] = 0;

            if (sender) {
                ZOOM_SDK_NAMESPACE::SDKError err = sender->send((char*)chunk.data(), kChunk * sizeof(short), kRate);
                if (err == ZOOM_SDK_NAMESPACE::SDKERR_TOO_FREQUENT_CALL) {
                    Sleep(10);  // not an error: retry the same chunk
                    continue;
                }
                if (err == ZOOM_SDK_NAMESPACE::SDKERR_SUCCESS && count > 0) {
                    std::lock_guard<std::mutex> lock(m_mutex);
                    m_samples.erase(m_samples.begin(), m_samples.begin() + count);
                }
            }
            Sleep(10);
        }
    }

    std::mutex m_mutex;
    std::deque<short> m_samples;
    ZOOM_SDK_NAMESPACE::IZoomSDKAudioRawDataSender* m_sender;
    std::atomic<bool> m_running;
    DWORD m_startTick;
};

class CAudioIn : public ZOOM_SDK_NAMESPACE::IZoomSDKAudioRawDataDelegate
{
public:
    explicit CAudioIn(CAudioOut& out) : m_out(out), m_loudMs(0), m_packets(0) {}

    void onMixedAudioRawDataReceived(AudioRawData* data) override
    {
        unsigned int length = data->GetBufferLen();
        unsigned int rate = data->GetSampleRate();
        unsigned int channels = data->GetChannelNum();
        char* buffer = data->GetBuffer();
        if (!buffer || length == 0)
            return;

        // Report the first packet, so we can tell whether meeting audio is arriving at all.
        if (m_packets++ == 0)
            SendToPython("{\"v\":1,\"type\":\"status\",\"state\":\"audio_flow\",\"detail\":\"first meeting audio packet received (" +
                         std::to_string(length) + " bytes, " + std::to_string(rate) + " Hz)\"}");

        // Audio goes to Python as base64 PCM (16-bit, the channel count and rate are included).
        SendToPython("{\"v\":1,\"type\":\"audio\",\"user_id\":0,\"sample_rate\":" + std::to_string(rate) +
                     ",\"channels\":" + std::to_string(channels) + ",\"data\":\"" + Base64Encode(buffer, length) + "\"}");

        DetectBargeIn((const short*)buffer, length / sizeof(short), rate);
    }

    void onOneWayAudioRawDataReceived(AudioRawData*, uint32_t) override {}
    void onShareAudioRawDataReceived(AudioRawData*, uint32_t) override {}
    void onOneWayInterpreterAudioRawDataReceived(AudioRawData*, const zchar_t*) override {}

private:
    // Crude energy check: sustained speech above the threshold for 150 ms while playing stops playback.
    // Ignored for the first 500 ms of playback, so the bot's own voice doesn't stop it.
    // Silero VAD is not used yet because its license is unresolved.
    void DetectBargeIn(const short* samples, size_t count, unsigned int rate)
    {
        if (!m_out.IsPlaying() || m_out.MsSincePlaybackStart() < 500) {
            m_loudMs = 0;
            return;
        }
        if (count == 0 || rate == 0)
            return;

        double sum = 0;
        for (size_t i = 0; i < count; ++i)
            sum += (double)samples[i] * samples[i];
        double rms = std::sqrt(sum / count);
        unsigned int ms = (unsigned int)(count * 1000 / rate);

        const double kThreshold = 1500.0;  // out of 32767; tune during testing
        m_loudMs = (rms > kThreshold) ? m_loudMs + ms : 0;
        if (m_loudMs >= 150) {
            m_out.Clear();
            m_loudMs = 0;
            SendToPython("{\"v\":1,\"type\":\"barge_in\"}");
        }
    }

    CAudioOut& m_out;
    unsigned int m_loudMs;
    unsigned long m_packets;
};

// The SDK keeps pointers to these, so they must outlive the meeting.
inline CAudioOut& GetAudioOut()
{
    static CAudioOut out;
    return out;
}

inline CAudioIn& GetAudioIn()
{
    static CAudioIn in(GetAudioOut());
    return in;
}

// Makes a sine tone as PCM at the playback rate. Used for the Phase 0 tone test.
inline std::vector<short> MakeTone(int milliseconds, double frequency)
{
    const double pi = 3.14159265358979323846;
    int count = CAudioOut::kRate * milliseconds / 1000;
    std::vector<short> tone(count);
    for (int i = 0; i < count; ++i)
        tone[i] = (short)(8000.0 * std::sin(2.0 * pi * frequency * i / CAudioOut::kRate));
    return tone;
}
