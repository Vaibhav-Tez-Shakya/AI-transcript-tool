// Zoom Meeting SDK session for the Cruz Scribe bridge.
// Flow: initialize the SDK, authenticate with a JWT, then join the meeting once authentication succeeds.
// The bot waits in the waiting room until the host admits it.
#pragma once

#include <windows.h>  // must come before the Zoom headers, which use Windows types such as HWND
#include <functional>
#include <string>

#include "zoom_sdk.h"
#include "zoom_sdk_def.h"
#include "auth_service_interface.h"
#include "meeting_service_interface.h"
#include "network_connection_handler_interface.h"

// Sends one JSON line to the Python client. Defined in main.cpp.
void SendToPython(const std::string& json);
// Runs a task on the main thread, where the Zoom SDK must be called. Defined in main.cpp.
void PostToMainThread(std::function<void()> task);

class CZoomSession : public ZOOM_SDK_NAMESPACE::IAuthServiceEvent,
                     public ZOOM_SDK_NAMESPACE::IMeetingServiceEvent,
                     public ZOOM_SDK_NAMESPACE::INetworkConnectionHandler
{
public:
    CZoomSession();
    ~CZoomSession();

    // Starts the join: initializes the SDK if needed, authenticates, then joins once authenticated.
    // obfToken is required for meetings outside the app owner's account. It is single-use, so pass a fresh one.
    // zakToken lets the bot start the meeting as its host (use a host-level JWT with it). Empty for attendee joins.
    bool StartJoin(const std::wstring& jwt, unsigned long long meetingNumber,
                   const std::wstring& passcode, const std::wstring& displayName,
                   const std::wstring& obfToken, const std::wstring& zakToken);
    void LeaveMeeting();

    // Checks the JWT only: initializes the SDK and authenticates, without joining a meeting.
    bool CheckAuth(const std::wstring& jwt);

    // IAuthServiceEvent
    void onAuthenticationReturn(ZOOM_SDK_NAMESPACE::AuthResult ret) override;
    void onLoginReturnWithReason(ZOOM_SDK_NAMESPACE::LOGINSTATUS ret, ZOOM_SDK_NAMESPACE::IAccountInfo* pAccountInfo, ZOOM_SDK_NAMESPACE::LoginFailReason reason) override;
    void onLogout() override;
    void onZoomIdentityExpired() override;
    void onZoomAuthIdentityExpired() override;
    void onNotificationServiceStatus(ZOOM_SDK_NAMESPACE::SDKNotificationServiceStatus status, ZOOM_SDK_NAMESPACE::SDKNotificationServiceError error) override;

    // IMeetingServiceEvent
    void onMeetingStatusChanged(ZOOM_SDK_NAMESPACE::MeetingStatus status, int iResult = 0) override;
    void onMeetingStatisticsWarningNotification(ZOOM_SDK_NAMESPACE::StatisticsWarningType type) override;
    void onMeetingParameterNotification(const ZOOM_SDK_NAMESPACE::MeetingParameter* meeting_param) override;
    void onSuspendParticipantsActivities() override;
    void onAICompanionActiveChangeNotice(bool bActive) override;
    void onMeetingTopicChanged(const zchar_t* sTopic) override;
    void onMeetingFullToWatchLiveStream(const zchar_t* sLiveStreamUrl) override;
    void onUserNetworkStatusChanged(ZOOM_SDK_NAMESPACE::MeetingComponentType type, ZOOM_SDK_NAMESPACE::ConnectionQuality level, unsigned int userId, bool uplink) override;
    void onAppSignalPanelUpdated(ZOOM_SDK_NAMESPACE::IMeetingAppSignalHandler* pHandler) override;

    // INetworkConnectionHandler
    void onProxyDetectComplete() override;
    void onProxySettingNotification(ZOOM_SDK_NAMESPACE::IProxySettingHandler* handler) override;
    void onSSLCertVerifyNotification(ZOOM_SDK_NAMESPACE::ISSLCertVerificationHandler* handler) override;

private:
    bool EnsureInitialized();
    void TryAuth();  // authenticates once the SDK has finished proxy detection
    void Join();
    void StartAudio();
    // Asks for recording privilege and subscribes to meeting audio. Retries every 5 seconds until it works,
    // so that making the bot co-host later takes effect without a restart.
    void TryRawAudio(int attempt);
    void ReportStatus(const std::string& state, const std::string& detail);

    ZOOM_SDK_NAMESPACE::IAuthService* m_pAuthService;
    ZOOM_SDK_NAMESPACE::IMeetingService* m_pMeetingService;
    ZOOM_SDK_NAMESPACE::INetworkConnectionHelper* m_pNetworkHelper;
    bool m_bInitialized;
    bool m_bProxyReady;
    bool m_bAuthStarted;

    // Kept alive for the whole session: the SDK reads these strings after the calls return.
    std::wstring m_webDomain;
    std::wstring m_jwt;
    std::wstring m_passcode;
    std::wstring m_displayName;
    std::wstring m_obfToken;
    std::wstring m_zakToken;
    unsigned long long m_meetingNumber;
    bool m_bJoinPending;
};
