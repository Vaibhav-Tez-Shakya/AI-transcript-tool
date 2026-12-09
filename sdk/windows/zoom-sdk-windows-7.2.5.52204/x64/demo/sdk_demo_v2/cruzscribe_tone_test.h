#pragma once
// Phase 0 tone test for Cruz Scribe.
// Sends a 2-second 440 Hz tone into the meeting through the SDK's virtual microphone.

#include <cmath>
#include <thread>
#include <windows.h>
#include "rawdata/zoom_rawdata_api.h"
#include "rawdata/rawdata_audio_helper_interface.h"

class CCruzScribeToneSender : public ZOOM_SDK_NAMESPACE::IZoomSDKVirtualAudioMicEvent
{
public:
	CCruzScribeToneSender() : m_pSender(nullptr), m_bSending(false) {}

	void onMicInitialize(ZOOM_SDK_NAMESPACE::IZoomSDKAudioRawDataSender* pSender) override
	{
		m_pSender = pSender;
		OutputDebugStringA("CruzScribe tone: mic initialized\n");
	}

	void onMicStartSend() override
	{
		if (m_bSending)
			return;
		m_bSending = true;
		OutputDebugStringA("CruzScribe tone: start sending\n");
		std::thread(&CCruzScribeToneSender::SendTone, this).detach();
	}

	void onMicStopSend() override
	{
		m_bSending = false;
		OutputDebugStringA("CruzScribe tone: stop sending\n");
	}

	void onMicUninitialized() override
	{
		m_bSending = false;
		m_pSender = nullptr;
		OutputDebugStringA("CruzScribe tone: mic uninitialized\n");
	}

private:
	// Sends 2 seconds of audio in 10 ms chunks, the size the SDK recommends.
	void SendTone()
	{
		const int sampleRate = 32000;
		const int samplesPerChunk = sampleRate / 100; // 10 ms
		const int totalChunks = 200;                  // 2 seconds
		const double frequency = 440.0;
		const double amplitude = 8000.0;
		const double pi = 3.14159265358979323846;

		short chunk[320];
		int sentChunks = 0;

		while (sentChunks < totalChunks && m_bSending && m_pSender)
		{
			for (int i = 0; i < samplesPerChunk; ++i)
			{
				double t = (double)(sentChunks * samplesPerChunk + i) / sampleRate;
				chunk[i] = (short)(amplitude * sin(2.0 * pi * frequency * t));
			}

			ZOOM_SDK_NAMESPACE::SDKError err = m_pSender->send((char*)chunk, samplesPerChunk * sizeof(short), sampleRate);
			if (err == ZOOM_SDK_NAMESPACE::SDKERR_TOO_FREQUENT_CALL)
			{
				Sleep(10); // not a real error: wait and retry the same chunk
				continue;
			}
			if (err != ZOOM_SDK_NAMESPACE::SDKERR_SUCCESS)
			{
				char msg[128];
				sprintf_s(msg, "CruzScribe tone: send failed, error %d\n", (int)err);
				OutputDebugStringA(msg);
				break;
			}

			++sentChunks;
			Sleep(10);
		}

		char done[128];
		sprintf_s(done, "CruzScribe tone: sent %d of %d chunks\n", sentChunks, totalChunks);
		OutputDebugStringA(done);
		m_bSending = false;
	}

	ZOOM_SDK_NAMESPACE::IZoomSDKAudioRawDataSender* m_pSender;
	bool m_bSending;
};

// One shared instance for the demo. The SDK keeps a pointer to it, so it must outlive the meeting.
inline CCruzScribeToneSender& GetCruzScribeToneSender()
{
	static CCruzScribeToneSender sender;
	return sender;
}

// Call once the bot is in the meeting. Returns the SDK error code (0 = success).
inline int StartCruzScribeTone()
{
	ZOOM_SDK_NAMESPACE::IZoomSDKAudioRawDataHelper* pHelper = ZOOM_SDK_NAMESPACE::GetAudioRawdataHelper();
	if (!pHelper)
	{
		OutputDebugStringA("CruzScribe tone: raw data helper not available\n");
		return -1;
	}
	ZOOM_SDK_NAMESPACE::SDKError err = pHelper->setExternalAudioSource(&GetCruzScribeToneSender());
	char msg[128];
	sprintf_s(msg, "CruzScribe tone: setExternalAudioSource returned %d\n", (int)err);
	OutputDebugStringA(msg);
	return (int)err;
}
