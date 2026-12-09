#include "zoom_session.h"

#include <cstdio>
#include "audio_io.h"
#include "participants.h"
#include "speakers.h"

using namespace ZOOM_SDK_NAMESPACE;

CZoomSession::CZoomSession()
    : m_pAuthService(nullptr),
      m_pMeetingService(nullptr),
      m_pNetworkHelper(nullptr),
      m_bInitialized(false),
      m_bProxyReady(false),
      m_bAuthStarted(false),
      m_meetingNumber(0),
      m_bJoinPending(false)
{
}

CZoomSession::~CZoomSession()
{
    // The SDK is cleaned up when the process exits. Explicit cleanup can be added once join is verified.
}

// Reports a state to Python. Never includes the passcode or JWT.
void CZoomSession::ReportStatus(const std::string& state, const std::string& detail)
{
    SendToPython("{\"v\":1,\"type\":\"status\",\"state\":\"" + state + "\",\"detail\":\"" + detail + "\"}");
}

// Initializes the SDK, the auth and meeting services, and the network handler that signals when proxy detection is done.
bool CZoomSession::EnsureInitialized()
{
    if (m_bInitialized)
        return true;

    m_webDomain = L"zoom.us";

    InitParam param;
    param.strWebDomain = m_webDomain.c_str();
    param.strSupportUrl = L"https://zoom.us";
    param.emLanguageID = LANGUAGE_English;
    param.enableLogByDefault = true;
    param.enableGenerateDump = true;

    SDKError err = InitSDK(param);
    if (err != SDKERR_SUCCESS) {
        char msg[128];
        sprintf_s(msg, "InitSDK failed with code %d", (int)err);
        ReportStatus("failed", msg);
        return false;
    }

    CreateAuthService(&m_pAuthService);
    if (m_pAuthService)
        m_pAuthService->SetEvent(this);

    CreateMeetingService(&m_pMeetingService);
    if (m_pMeetingService)
        m_pMeetingService->SetEvent(this);

    // The sample app waits for proxy detection before it authenticates. Do the same.
    CreateNetworkConnectionHelper(&m_pNetworkHelper);
    if (m_pNetworkHelper)
        m_pNetworkHelper->RegisterNetworkConnectionHandler(this);
    else
        m_bProxyReady = true;  // no network helper: proceed without waiting

    m_bInitialized = true;
    ReportStatus("initialized", "SDK initialized, waiting for network check");
    return true;
}

// Authenticates once the SDK is ready, and never twice.
void CZoomSession::TryAuth()
{
    if (!m_bProxyReady || m_bAuthStarted || m_jwt.empty() || !m_pAuthService)
        return;

    m_bAuthStarted = true;
    AuthContext ctx;
    ctx.jwt_token = m_jwt.c_str();

    ReportStatus("authenticating", "checking the SDK token");
    SDKError err = m_pAuthService->SDKAuth(ctx);
    if (err != SDKERR_SUCCESS) {
        m_bAuthStarted = false;
        m_bJoinPending = false;
        char msg[128];
        sprintf_s(msg, "SDKAuth failed with code %d", (int)err);
        ReportStatus("failed", msg);
    }
}

bool CZoomSession::StartJoin(const std::wstring& jwt, unsigned long long meetingNumber,
                             const std::wstring& passcode, const std::wstring& displayName,
                             const std::wstring& obfToken, const std::wstring& zakToken)
{
    if (!EnsureInitialized())
        return false;

    m_jwt = jwt;
    m_meetingNumber = meetingNumber;
    m_passcode = passcode;
    m_displayName = displayName;
    m_obfToken = obfToken;
    m_zakToken = zakToken;
    m_bJoinPending = true;
    m_bAuthStarted = false;
    TryAuth();
    return true;
}

bool CZoomSession::CheckAuth(const std::wstring& jwt)
{
    if (!EnsureInitialized())
        return false;

    m_jwt = jwt;
    m_bJoinPending = false;  // authenticate only; never join
    m_bAuthStarted = false;
    TryAuth();
    return true;
}

// Called after successful authentication. Joins as a participant without a Zoom login.
void CZoomSession::Join()
{
    if (!m_pMeetingService) {
        ReportStatus("failed", "meeting service not available");
        return;
    }

    JoinParam joinParam;
    joinParam.userType = SDK_UT_WITHOUT_LOGIN;
    JoinParam4WithoutLogin& p = joinParam.param.withoutloginuserJoin;
    p.meetingNumber = m_meetingNumber;
    p.vanityID = nullptr;
    p.userName = m_displayName.c_str();
    p.psw = m_passcode.c_str();
    p.hDirectShareAppWnd = nullptr;
    p.customer_key = nullptr;
    p.webinarToken = nullptr;
    p.onBehalfToken = m_obfToken.empty() ? nullptr : m_obfToken.c_str();
    p.userZAK = m_zakToken.empty() ? nullptr : m_zakToken.c_str();  // host token: lets the bot start the meeting
    p.isDirectShareDesktop = false;
    p.isVideoOff = true;   // the bot does not send video
    p.isAudioOff = false;

    m_bJoinPending = false;
    SDKError err = m_pMeetingService->Join(joinParam);
    if (err != SDKERR_SUCCESS) {
        char msg[128];
        sprintf_s(msg, "Join failed with code %d", (int)err);
        ReportStatus("failed", msg);
    }
}

// Retries the recording permission and the audio subscription until they succeed, up to about 2 minutes.
void CZoomSession::TryRawAudio(int attempt)
{
    IZoomSDKAudioRawDataHelper* helper = GetAudioRawdataHelper();
    if (!helper || !m_pMeetingService)
        return;

    if (attempt == 1)
        ReportStatus("raw_data_license", HasRawdataLicense() ? "app has the raw data license" : "app does NOT have the raw data license");

    IMeetingRecordingController* recording = m_pMeetingService->GetMeetingRecordingController();
    SDKError canStart = recording ? recording->CanStartRawRecording() : SDKERR_NO_IMPL;
    if (canStart == SDKERR_SUCCESS)
        recording->StartRawRecording();

    SDKError subscribed = helper->subscribe(&GetAudioIn());
    char msg[200];
    sprintf_s(msg, "attempt %d: recording %d, audio subscribe %d", attempt, (int)canStart, (int)subscribed);
    ReportStatus("raw_audio_attempt", msg);

    if (subscribed == SDKERR_SUCCESS) {
        ReportStatus("audio_flow_ready", "subscribed to meeting audio");
        return;
    }
    if (attempt < 24) {
        std::thread([this, attempt] {
            Sleep(5000);
            PostToMainThread([this, attempt] { TryRawAudio(attempt + 1); });
        }).detach();
    } else {
        ReportStatus("failed", "no meeting audio after 2 minutes; make the bot co-host and retry");
    }
}

// Once in the meeting: receive the mixed meeting audio and enable playback into it.
void CZoomSession::StartAudio()
{
    IZoomSDKAudioRawDataHelper* helper = GetAudioRawdataHelper();
    if (!helper) {
        ReportStatus("failed", "audio helper not available");
        return;
    }
    // Raw audio needs recording privilege. The app gets it when it is host or co-host, or when the host grants it.
    // Ask for it first, and report what happened, so the cause is visible in the log.
    if (m_pMeetingService) {
        IMeetingRecordingController* recording = m_pMeetingService->GetMeetingRecordingController();
        if (recording) {
            SDKError canStart = recording->CanStartRawRecording();
            char canMsg[160];
            sprintf_s(canMsg, "can start raw recording returned %d", (int)canStart);
            ReportStatus("raw_recording_check", canMsg);
            if (canStart == SDKERR_SUCCESS) {
                SDKError started = recording->StartRawRecording();
                char startMsg[160];
                sprintf_s(startMsg, "start raw recording returned %d", (int)started);
                ReportStatus("raw_recording_start", startMsg);
            }
        }
    }

    SDKError subscribeResult = helper->subscribe(&GetAudioIn());
    char subscribeMsg[160];
    sprintf_s(subscribeMsg, "audio subscribe returned %d", (int)subscribeResult);
    ReportStatus("audio_subscribe", subscribeMsg);
    SDKError playbackResult = helper->setExternalAudioSource(&GetAudioOut());
    char playbackMsg[160];
    sprintf_s(playbackMsg, "playback source returned %d", (int)playbackResult);
    ReportStatus("audio_playback", playbackMsg);
    ReportStatus("audio_ready", "meeting audio is on, playback is ready");
    GetAudioOut().Enqueue(MakeTone(2000, 440.0));  // Phase 0 tone test: a 2-second tone at join

    // Active speakers: who is talking, so questions can be matched to a person.
    if (m_pMeetingService) {
        IMeetingAudioController* audio = m_pMeetingService->GetMeetingAudioController();
        if (audio)
            audio->SetEvent(&GetActiveSpeakerEvents());
    }

    // Keep trying for meeting audio, so that a co-host change made after joining still takes effect.
    TryRawAudio(1);

    // Participant roles: host and co-host changes, and the people already in the meeting.
    if (m_pMeetingService) {
        IMeetingParticipantsController* participants = m_pMeetingService->GetMeetingParticipantsController();
        if (participants) {
            GetParticipantEvents().SetController(participants);
            participants->SetEvent(&GetParticipantEvents());
            GetParticipantEvents().ReportCurrent();
        }
    }
}

void CZoomSession::LeaveMeeting()
{
    if (m_pMeetingService) {
        m_pMeetingService->Leave(LEAVE_MEETING);
        ReportStatus("leaving", "leave requested");
    }
}

// ---- INetworkConnectionHandler ----

void CZoomSession::onProxyDetectComplete()
{
    m_bProxyReady = true;
    ReportStatus("network_ready", "network check complete");
    TryAuth();
}

void CZoomSession::onProxySettingNotification(IProxySettingHandler*)
{
    // The bot does not use a proxy yet. Proxy login would need a UI or config change.
}

void CZoomSession::onSSLCertVerifyNotification(ISSLCertVerificationHandler*)
{
    // Certificate checks use the SDK defaults.
}

// ---- IAuthServiceEvent ----

void CZoomSession::onAuthenticationReturn(AuthResult ret)
{
    if (ret == AUTHRET_SUCCESS) {
        ReportStatus("authenticated", "SDK token accepted");
        if (m_bJoinPending)
            Join();
        return;
    }
    m_bJoinPending = false;
    m_bAuthStarted = false;
    char msg[128];
    sprintf_s(msg, "authentication failed with code %d", (int)ret);
    ReportStatus("failed", msg);
}

void CZoomSession::onLoginReturnWithReason(LOGINSTATUS, IAccountInfo*, LoginFailReason) {}
void CZoomSession::onLogout() {}
void CZoomSession::onZoomIdentityExpired() {}
void CZoomSession::onZoomAuthIdentityExpired() {}
void CZoomSession::onNotificationServiceStatus(SDKNotificationServiceStatus, SDKNotificationServiceError) {}

// ---- IMeetingServiceEvent ----

void CZoomSession::onMeetingStatusChanged(MeetingStatus status, int iResult)
{
    switch (status) {
    case MEETING_STATUS_CONNECTING:
        ReportStatus("joining", "connecting to meeting");
        break;
    case MEETING_STATUS_WAITINGFORHOST:
    case MEETING_STATUS_IN_WAITING_ROOM:
        ReportStatus("waiting_room", "waiting for the host to admit the bot");
        break;
    case MEETING_STATUS_INMEETING:
        ReportStatus("in_meeting", "admitted to the meeting");
        StartAudio();
        break;
    case MEETING_STATUS_FAILED: {
        char msg[128];
        sprintf_s(msg, "meeting failed, reason %d", iResult);
        ReportStatus("failed", msg);
        break;
    }
    case MEETING_STATUS_ENDED: {
        char msg[128];
        sprintf_s(msg, "meeting ended, reason %d", iResult);
        ReportStatus("ended", msg);
        break;
    }
    default:
        break;  // other states are not needed yet
    }
}

void CZoomSession::onMeetingStatisticsWarningNotification(StatisticsWarningType) {}
void CZoomSession::onMeetingParameterNotification(const MeetingParameter*) {}
void CZoomSession::onSuspendParticipantsActivities() {}
void CZoomSession::onAICompanionActiveChangeNotice(bool) {}
void CZoomSession::onMeetingTopicChanged(const zchar_t*) {}
void CZoomSession::onMeetingFullToWatchLiveStream(const zchar_t*) {}
void CZoomSession::onUserNetworkStatusChanged(MeetingComponentType, ConnectionQuality, unsigned int, bool) {}
void CZoomSession::onAppSignalPanelUpdated(IMeetingAppSignalHandler*) {}
