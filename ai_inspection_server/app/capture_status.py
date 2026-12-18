"""Classification for live telemetry and historical rounds."""

UNCLAIMED = "取帧任务到期，终端未领取"
NO_RETURN = "终端已领取，中台未按时收到视频帧"
QUEUE_ERROR = "中台取帧队列读写异常"

# Only fixed labels and suggestions cross the monitoring boundary.
GUIDE = {
    "网络不通": "在地块终端核对摄像头 IP、端口及网络路由。",
    "鉴权失败": "核对设备账号、密码和取流权限，避免反复尝试导致锁定。",
    "路径错误": "核对通道号、主子码流及 RTSP 路径模板。",
    "现场取流超时": "核对现场链路和摄像头响应，仅凭超时无法判断离线。",
    "现场已连接未取帧": "检查现场码流、关键帧间隔和编码兼容性。",
    "终端未领取": "查看终端心跳、取流任务积压及中台接口连通性。",
    "已领取未回帧": "检查终端取流耗时、上传链路及中台接收日志。",
    "中台队列异常": "检查中台任务库、目录权限及可用空间。",
    "中台处理失败": "检查中台 FFmpeg 解码、裁剪区域与截图目录写入。",
    "回帧状态待确认": "中台未收到视频帧，缺少任务领取证据。",
    "现场原因待确认": "现场返回取帧失败，需核对终端日志及摄像头连接。",
    "原因待确认": "缺少具体失败原因，请查看对应时刻的取帧日志。",
}
_REASONS = {
    "RTSP 连接失败": "网络不通", "RTSP 鉴权失败": "鉴权失败",
    "RTSP 路径不存在": "路径错误", "RTSP 取流超时": "现场取流超时",
    "中台未收到终端视频帧": "回帧状态待确认", "现场取帧失败": "现场原因待确认",
    UNCLAIMED: "终端未领取", NO_RETURN: "已领取未回帧", QUEUE_ERROR: "中台队列异常",
}


def diagnosis(reason):
    if not isinstance(reason, str):
        return "原因待确认"
    if reason.startswith(("中台视频帧解码或写入失败", "ffmpeg 输出为空文件")):
        return "中台处理失败"
    if reason.startswith("已连接摄像头"):
        return "现场已连接未取帧"
    return _REASONS.get(reason, "原因待确认")


NETWORK = "摄像头 IP 或端口不通"
AUTH = "账号或密码校验失败"
CAPTURE = "在线截图失败"


def _status(code, cause):
    # Keep the live error-code precedence when an older relay supplies conflicting text.
    if code == "stream_auth" or cause == "鉴权失败":
        return "offline", AUTH
    if code == "stream_unreachable" or cause == "网络不通":
        return "offline", NETWORK
    if code == "stream_path" or cause == "路径错误":
        return "healthy", "取流路径不存在"
    if cause in ("中台处理失败", "现场已连接未取帧"):
        return "healthy", CAPTURE
    if code == "stream_timeout" or cause == "现场取流超时":
        return "unknown", "取流超时，连接待确认"
    if cause in ("回帧状态待确认", "终端未领取", "已领取未回帧", "中台队列异常"):
        return "unknown", "中台未收到视频帧"
    return "unknown", "取帧失败，连接待确认"


def capture_status(code, detail):
    return _status(code, diagnosis(detail))


def _outcome(cause):
    state, label = _status("", cause)
    if label == "取流路径不存在":
        return label
    return {"offline": "离线", "healthy": "截图失败", "unknown": "连接待确认"}[state]


def round_outcome(outcome, reason):
    return _outcome(diagnosis(reason)) if outcome == "截图失败" else outcome


def round_view(row):
    data = dict(row)
    if data["outcome"] == "截图失败":
        cause = diagnosis(data["reason"])
        data.update(cause=cause, suggestion=GUIDE[cause], outcome=_outcome(cause))
    return data
