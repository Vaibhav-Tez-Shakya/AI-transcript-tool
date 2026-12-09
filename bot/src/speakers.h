// Active-speaker events for the Cruz Scribe bridge. Sent to Python as "active_speaker" messages.
#pragma once

#include <string>

#include "participants.h"  // brings in the Zoom meeting headers and SendToPython

class CActiveSpeakerEvents : public ZOOM_SDK_NAMESPACE::IMeetingAudioCtrlEvent
{
public:
    void onUserAudioStatusChange(ZOOM_SDK_NAMESPACE::IList<ZOOM_SDK_NAMESPACE::IUserAudioStatus*>* lstAudioStatusChange,
                                 const zchar_t* strAudioStatusList = nullptr) override
    {
        // Mute and unmute changes are not needed for speaker identification.
    }

    void onUserActiveAudioChange(ZOOM_SDK_NAMESPACE::IList<unsigned int>* plstActiveAudio) override
    {
        if (!plstActiveAudio)
            return;
        for (int i = 0; i < plstActiveAudio->GetCount(); ++i) {
            SendToPython("{\"v\":1,\"type\":\"active_speaker\",\"user_id\":" +
                         std::to_string(plstActiveAudio->GetItem(i)) + "}");
        }
    }

    void onJoin3rdPartyTelephonyAudio(const zchar_t* audioInfo) override {}

    void onHostRequestStartAudio(ZOOM_SDK_NAMESPACE::IRequestStartAudioHandler* handler_) override {}

    void onMuteOnEntryStatusChange(bool bEnabled) override {}
};

// Lives for the whole process, since the SDK keeps a pointer to it.
inline CActiveSpeakerEvents& GetActiveSpeakerEvents()
{
    static CActiveSpeakerEvents events;
    return events;
}
