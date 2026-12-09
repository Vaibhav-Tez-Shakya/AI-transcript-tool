// Participant events for the Cruz Scribe bridge: who joined, who left, and who is host or co-host.
// Sent to Python as "participant" messages. See docs\bridge-protocol.md.
#pragma once

#include <windows.h>
#include <string>

// The Zoom headers depend on each other, so the meeting headers come first.
#include "zoom_sdk.h"
#include "zoom_sdk_def.h"
#include "meeting_service_interface.h"
#include "meeting_service_components/meeting_audio_interface.h"  // defines AudioType
#include "meeting_service_components/meeting_participants_ctrl_interface.h"

// Sends one JSON line to the Python client. Defined in main.cpp.
void SendToPython(const std::string& json);

inline std::string Utf8(const zchar_t* text)
{
    if (!text)
        return "";
    int length = WideCharToMultiByte(CP_UTF8, 0, text, -1, nullptr, 0, nullptr, nullptr);
    if (length <= 1)
        return "";
    std::string out(length - 1, '\0');
    WideCharToMultiByte(CP_UTF8, 0, text, -1, &out[0], length, nullptr, nullptr);
    return out;
}

// Escapes a value for use inside a JSON string.
inline std::string JsonEscape(const std::string& text)
{
    std::string out;
    for (char c : text) {
        if (c == '"' || c == '\\') {
            out.push_back('\\');
            out.push_back(c);
        } else if (c == '\n') {
            out += "\\n";
        } else if ((unsigned char)c >= 0x20) {
            out.push_back(c);
        }
    }
    return out;
}

class CParticipantEvents : public ZOOM_SDK_NAMESPACE::IMeetingParticipantsCtrlEvent
{
public:
    CParticipantEvents() : m_controller(nullptr) {}

    void SetController(ZOOM_SDK_NAMESPACE::IMeetingParticipantsController* controller) { m_controller = controller; }

    // Reports everyone in the meeting when the bot joins, so roles are known from the start.
    void ReportCurrent()
    {
        if (!m_controller)
            return;
        ZOOM_SDK_NAMESPACE::IList<unsigned int>* list = m_controller->GetParticipantsList();
        if (list)
            Report(list, "join");
    }

    void onUserJoin(ZOOM_SDK_NAMESPACE::IList<unsigned int>* lstUserID, const zchar_t* strUserList = nullptr) override
    {
        Report(lstUserID, "join");
    }

    void onUserLeft(ZOOM_SDK_NAMESPACE::IList<unsigned int>* lstUserID, const zchar_t* strUserList = nullptr) override
    {
        Report(lstUserID, "leave");
    }

    void onHostChangeNotification(unsigned int userId) override
    {
        SendRole(userId, "host");
    }

    void onLowOrRaiseHandStatusChanged(bool bLow, unsigned int userid) override {}

    void onUserNamesChanged(ZOOM_SDK_NAMESPACE::IList<unsigned int>* lstUserID) override
    {
        Report(lstUserID, "name_change");
    }

    void onCoHostChangeNotification(unsigned int userId, bool isCoHost) override
    {
        SendRole(userId, isCoHost ? "cohost" : "attendee");
    }

    void onAllowParticipantsRenameNotification(bool bAllow) override {}
    void onAllowParticipantsUnmuteSelfNotification(bool bAllow) override {}
    void onAllowParticipantsStartVideoNotification(bool bAllow) override {}
    void onAllowParticipantsShareWhiteBoardNotification(bool bAllow) override {}
    void onRequestLocalRecordingPrivilegeChanged(ZOOM_SDK_NAMESPACE::LocalRecordingRequestPrivilegeStatus status) override {}
    void onInMeetingUserAvatarPathUpdated(unsigned int userID) override {}
    void onInvalidReclaimHostkey() override {}
    void onLocalRecordingStatusChanged(unsigned int user_id, ZOOM_SDK_NAMESPACE::RecordingStatus status) override {}
    void onAllHandsLowered() override {}
    void onParticipantProfilePictureStatusChange(bool bHidden) override {}
    void onFocusModeStateChanged(bool bEnabled) override {}
    void onFocusModeShareTypeChanged(ZOOM_SDK_NAMESPACE::FocusModeShareType type) override {}
    void onAllowParticipantsRequestCloudRecording(bool bAllow) override {}
    void onBotAuthorizerRelationChanged(unsigned int authorizeUserID) override {}
    void onVirtualNameTagStatusChanged(bool bOn, unsigned int userID) override {}
    void onVirtualNameTagRosterInfoUpdated(unsigned int userID) override {}
    void onCreateCompanionRelation(unsigned int parentUserID, unsigned int childUserID) override {}
    void onRemoveCompanionRelation(unsigned int childUserID) override {}
    void onGrantCoOwnerPrivilegeChanged(bool canGrantOther) override {}

private:
    void Report(ZOOM_SDK_NAMESPACE::IList<unsigned int>* list, const char* event)
    {
        if (!list || !m_controller)
            return;
        for (int i = 0; i < list->GetCount(); ++i) {
            unsigned int userId = list->GetItem(i);
            ZOOM_SDK_NAMESPACE::IUserInfo* info = m_controller->GetUserByUserID(userId);
            std::string name = info ? Utf8(info->GetUserName()) : "";
            std::string role = (info && info->IsHost()) ? "host" : "attendee";
            SendToPython("{\"v\":1,\"type\":\"participant\",\"event\":\"" + std::string(event) +
                         "\",\"user_id\":" + std::to_string(userId) + ",\"name\":\"" + JsonEscape(name) +
                         "\",\"role\":\"" + role + "\"}");
        }
    }

    void SendRole(unsigned int userId, const char* role)
    {
        SendToPython("{\"v\":1,\"type\":\"participant\",\"event\":\"role_change\",\"user_id\":" +
                     std::to_string(userId) + ",\"role\":\"" + role + "\"}");
    }

    ZOOM_SDK_NAMESPACE::IMeetingParticipantsController* m_controller;
};

// Lives for the whole process, since the SDK keeps a pointer to it.
inline CParticipantEvents& GetParticipantEvents()
{
    static CParticipantEvents events;
    return events;
}
