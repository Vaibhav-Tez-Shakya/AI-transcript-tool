// Cruz Scribe bridge: accepts one Python client on localhost and exchanges
// newline-delimited JSON messages. See docs\bridge-protocol.md.
//
// Commands from Python: join, leave, speak, stop_speaking, announce.
// Events to Python: status, error.

#define WIN32_LEAN_AND_MEAN
#include <winsock2.h>
#include <ws2tcpip.h>
#include <windows.h>
#include <cstdio>
#include <functional>
#include <mutex>
#include <queue>
#include <string>
#include <thread>

#include "audio_io.h"
#include "base64.h"
#include "zoom_session.h"

#pragma comment(lib, "ws2_32.lib")

static const int kPort = 9876;

static std::mutex g_sendMutex;
static SOCKET g_client = INVALID_SOCKET;
static CZoomSession g_session;

// The Zoom SDK must be called from the main thread, which pumps Windows messages.
// Other threads queue their SDK calls here.
static DWORD g_mainThreadId = 0;
static std::mutex g_taskMutex;
static std::queue<std::function<void()>> g_tasks;

static void RunOnMainThread(std::function<void()> task)
{
    {
        std::lock_guard<std::mutex> lock(g_taskMutex);
        g_tasks.push(std::move(task));
    }
    PostThreadMessage(g_mainThreadId, WM_APP, 0, 0);
}

void PostToMainThread(std::function<void()> task)
{
    RunOnMainThread(std::move(task));
}

static void RunQueuedTasks()
{
    while (true) {
        std::function<void()> task;
        {
            std::lock_guard<std::mutex> lock(g_taskMutex);
            if (g_tasks.empty())
                return;
            task = std::move(g_tasks.front());
            g_tasks.pop();
        }
        task();
    }
}

// Sends one JSON message followed by a newline. Safe to call from Zoom callback threads.
void SendToPython(const std::string& json)
{
    std::lock_guard<std::mutex> lock(g_sendMutex);
    if (g_client == INVALID_SOCKET)
        return;
    std::string out = json + "\n";
    send(g_client, out.c_str(), (int)out.size(), 0);
}

// Returns the value of a string field, e.g. "type" in {"type":"join"}.
// Messages are flat and values carry no escaped quotes, so a simple search is enough.
static std::string GetString(const std::string& line, const std::string& key)
{
    std::string token = "\"" + key + "\"";
    size_t k = line.find(token);
    if (k == std::string::npos)
        return "";
    size_t open = line.find('"', line.find(':', k + token.size()) + 1);
    if (open == std::string::npos)
        return "";
    size_t close = line.find('"', open + 1);
    if (close == std::string::npos)
        return "";
    return line.substr(open + 1, close - open - 1);
}

static std::wstring ToWide(const std::string& s)
{
    if (s.empty())
        return L"";
    int len = MultiByteToWideChar(CP_UTF8, 0, s.c_str(), (int)s.size(), nullptr, 0);
    std::wstring w(len, L'\0');
    MultiByteToWideChar(CP_UTF8, 0, s.c_str(), (int)s.size(), &w[0], len);
    return w;
}

// Handles one message from Python.
static void HandleLine(const std::string& line)
{
    std::string type = GetString(line, "type");
    printf("<- %s\n", type.c_str());  // only the type is logged, never the passcode or JWT

    if (type == "join") {
        std::string number = GetString(line, "meeting_number");
        std::string passcode = GetString(line, "passcode");
        std::string jwt = GetString(line, "jwt");

        bool numberIsDigits = !number.empty() && number.find_first_not_of("0123456789") == std::string::npos;
        if (!numberIsDigits || jwt.empty()) {
            SendToPython("{\"v\":1,\"type\":\"error\",\"code\":\"bad_join\",\"message\":\"join needs a numeric meeting_number and a jwt\"}");
            return;
        }
        std::wstring name = ToWide(GetString(line, "display_name"));
        if (name.empty())
            name = L"Cruz Scribe";

        // obf_token is optional: needed only for meetings outside the app's own account.
        std::string obf = GetString(line, "obf_token");

        unsigned long long meetingNumber = _strtoui64(number.c_str(), nullptr, 10);
        std::wstring wideJwt = ToWide(jwt);
        std::wstring widePasscode = ToWide(passcode);
        std::wstring wideObf = ToWide(obf);
        std::wstring wideZak = ToWide(GetString(line, "zak_token"));  // optional: lets the bot start the meeting as host
        RunOnMainThread([=] { g_session.StartJoin(wideJwt, meetingNumber, widePasscode, name, wideObf, wideZak); });
    } else if (type == "check_auth") {
        std::string jwt = GetString(line, "jwt");
        if (jwt.empty()) {
            SendToPython("{\"v\":1,\"type\":\"error\",\"code\":\"bad_check\",\"message\":\"check_auth needs a jwt\"}");
            return;
        }
        std::wstring wideJwt = ToWide(jwt);
        RunOnMainThread([=] { g_session.CheckAuth(wideJwt); });
    } else if (type == "leave") {
        RunOnMainThread([] { g_session.LeaveMeeting(); });
    } else if (type == "play_audio") {
        // PCM 16-bit mono at the playback rate, base64 in "data". Python makes the speech.
        std::string rate = GetString(line, "sample_rate");
        if (rate != std::to_string(CAudioOut::kRate)) {
            SendToPython("{\"v\":1,\"type\":\"error\",\"code\":\"bad_audio\",\"message\":\"play_audio needs sample_rate 32000\"}");
            return;
        }
        std::vector<unsigned char> bytes = Base64Decode(GetString(line, "data"));
        std::vector<short> pcm(bytes.size() / 2);
        memcpy(pcm.data(), bytes.data(), pcm.size() * sizeof(short));
        GetAudioOut().Enqueue(pcm);
    } else if (type == "stop_speaking") {
        GetAudioOut().Clear();
    } else if (type == "speak" || type == "announce") {
        SendToPython("{\"v\":1,\"type\":\"error\",\"code\":\"use_play_audio\",\"message\":\"send audio with play_audio; speech is made in Python\"}");
    } else {
        SendToPython("{\"v\":1,\"type\":\"error\",\"code\":\"unknown_type\",\"message\":\"" + type + "\"}");
    }
}

// Reads from the client until it disconnects, handling each complete line.
static void ServeClient(SOCKET client)
{
    {
        std::lock_guard<std::mutex> lock(g_sendMutex);
        g_client = client;
    }
    SendToPython("{\"v\":1,\"type\":\"status\",\"state\":\"ready\",\"detail\":\"bridge listening\"}");

    std::string buffer;
    char chunk[4096];
    while (true) {
        int n = recv(client, chunk, sizeof(chunk), 0);
        if (n <= 0)
            break;
        buffer.append(chunk, n);

        size_t newline;
        while ((newline = buffer.find('\n')) != std::string::npos) {
            std::string line = buffer.substr(0, newline);
            buffer.erase(0, newline + 1);
            if (!line.empty())
                HandleLine(line);
        }
    }

    {
        std::lock_guard<std::mutex> lock(g_sendMutex);
        g_client = INVALID_SOCKET;
    }
    // The client is gone, so leave the meeting; otherwise the next join fails.
    RunOnMainThread([] { g_session.LeaveMeeting(); });
}

// Runs the socket server. Called on a background thread, so the main thread can pump Windows messages.
static int RunServer()
{
    WSADATA wsa;
    if (WSAStartup(MAKEWORD(2, 2), &wsa) != 0) {
        printf("WSAStartup failed\n");
        return 1;
    }

    SOCKET listener = socket(AF_INET, SOCK_STREAM, IPPROTO_TCP);
    if (listener == INVALID_SOCKET) {
        printf("socket failed\n");
        WSACleanup();
        return 1;
    }

    sockaddr_in addr = {};
    addr.sin_family = AF_INET;
    addr.sin_port = htons(kPort);
    inet_pton(AF_INET, "127.0.0.1", &addr.sin_addr);  // localhost only

    if (bind(listener, (sockaddr*)&addr, sizeof(addr)) == SOCKET_ERROR || listen(listener, 1) == SOCKET_ERROR) {
        printf("bind/listen failed on port %d (error %d)\n", kPort, WSAGetLastError());
        closesocket(listener);
        WSACleanup();
        return 1;
    }

    printf("Cruz Scribe bridge listening on 127.0.0.1:%d\n", kPort);
    while (true) {
        SOCKET client = accept(listener, nullptr, nullptr);
        if (client == INVALID_SOCKET)
            continue;
        printf("Python client connected\n");
        ServeClient(client);
        printf("Python client disconnected\n");
        closesocket(client);
    }

    closesocket(listener);
    WSACleanup();
    return 0;
}

int main()
{
    // The Zoom SDK delivers its callbacks through the Windows message queue, so the main thread must pump messages.
    g_mainThreadId = GetCurrentThreadId();
    std::thread server([] { RunServer(); });
    server.detach();

    MSG msg;
    while (GetMessage(&msg, nullptr, 0, 0) > 0) {
        if (msg.message == WM_APP) {
            RunQueuedTasks();  // SDK calls queued from the socket thread
            continue;
        }
        TranslateMessage(&msg);
        DispatchMessage(&msg);
    }
    return 0;
}
