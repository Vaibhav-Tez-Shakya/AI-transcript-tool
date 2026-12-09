#pragma once
#include "sdk_util.h"
#include "UIlib.h"
#include "resource.h"
#include "sdk_demo_app_common.h"

class CSDKLoggedInFlowUIEvent
{
public:
	virtual void onMeetingStatusChanged(ZOOM_SDK_NAMESPACE::MeetingStatus status, int iResult = 0) = 0;
	virtual void onMeetingStatisticsWarningNotification(ZOOM_SDK_NAMESPACE::StatisticsWarningType type) = 0;
	virtual void onMeetingParameterNotification(const ZOOM_SDK_NAMESPACE::MeetingParameter* meeting_param) = 0;
	virtual void onSuspendParticipantsActivities() = 0;

	virtual void OnDirectShareStatusUpdate(ZOOM_SDK_NAMESPACE::DirectShareStatus status, ZOOM_SDK_NAMESPACE::IDirectShareViaMeetingIDOrPairingCodeHandler* handler) = 0;
};

class CSDKLoggedInUIWorkFlow : public ZOOM_SDK_NAMESPACE::IMeetingServiceEvent,public ZOOM_SDK_NAMESPACE::IDirectShareServiceHelperEvent
{
public:
	CSDKLoggedInUIWorkFlow();
	virtual ~CSDKLoggedInUIWorkFlow();

	void SetUIEvent(CSDKLoggedInFlowUIEvent* event_);

	virtual void onMeetingStatusChanged(ZOOM_SDK_NAMESPACE::MeetingStatus status, int iResult = 0);
	virtual void onMeetingStatisticsWarningNotification(ZOOM_SDK_NAMESPACE::StatisticsWarningType type);
	virtual void onMeetingParameterNotification(const ZOOM_SDK_NAMESPACE::MeetingParameter* meeting_param);
	virtual void onSuspendParticipantsActivities();
	virtual void OnDirectShareStatusUpdate(ZOOM_SDK_NAMESPACE::DirectShareStatus status, ZOOM_SDK_NAMESPACE::IDirectShareViaMeetingIDOrPairingCodeHandler* handler);
	virtual void OnDirectShareSpecifyContent(ZOOM_SDK_NAMESPACE::IDirectShareSpecifyContentHandler* handler) {};
	virtual void onAICompanionActiveChangeNotice(bool bActive) {}
	virtual void onMeetingTopicChanged(const zchar_t* sTopic) {}
	virtual void onMeetingFullToWatchLiveStream(const zchar_t* sLiveStreamUrl) {}
	virtual void onUserNetworkStatusChanged(ZOOM_SDK_NAMESPACE::MeetingComponentType type, ZOOM_SDK_NAMESPACE::ConnectionQuality level, unsigned int userId, bool uplink) {}
	virtual void onAppSignalPanelUpdated(ZOOM_SDK_NAMESPACE::IMeetingAppSignalHandler* pHandler) {}
public:
	bool IsMeetingServiceReady();
	ZOOM_SDK_NAMESPACE::SDKError StartMeeting(ZOOM_SDK_NAMESPACE::StartParam& paramStartMeeting);
	ZOOM_SDK_NAMESPACE::SDKError EndMeeting();
	ZOOM_SDK_NAMESPACE::SDKError LeaveMeeting();
	ZOOM_SDK_NAMESPACE::SDKError BringMeetingToFront();
	ZOOM_SDK_NAMESPACE::SDKError DirectShare();

protected:
	CSDKLoggedInFlowUIEvent* m_pLoggedInFlowUIEvent;
	ZOOM_SDK_NAMESPACE::IMeetingService* m_pMeetingService;
	ZOOM_SDK_NAMESPACE::ISettingService* m_pSettingService;
	ZOOM_SDK_NAMESPACE::IDirectShareServiceHelper* m_pDirectShareService;
};
