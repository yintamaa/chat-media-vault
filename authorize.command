#!/usr/bin/python3
import json
import os
from pathlib import Path
import subprocess
import sys
from urllib.parse import urlsplit

WSL = sys.platform.startswith("linux") and "microsoft" in os.uname().release.lower()


def login(confirmed=False):
    args = [Path.home() / ".local/bin/bdpan", "login", "--json", "--no-check-update",
            "--auth-flow", "cli", "--skill-name", "baidu-drive", "--skill-version", "v1.7.8"]
    if confirmed:
        args.append("--auth-confirmed")
    result = subprocess.run(args, stdin=subprocess.DEVNULL, capture_output=True, timeout=60)
    reply = json.loads(result.stdout)
    return reply.get("data") or {}


def main():
    data = login()
    if data.get("status") == "confirmation_required":
        print(data["message"], flush=True)
        if input("同意请在这里输入 yes 并回车，直接回车取消：").strip().lower() != "yes":
            print("已取消。")
            return
        data = login(confirmed=True)
    if data.get("status") == "authorization_required":
        url = data["auth_url"]
        parsed = urlsplit(url)
        if parsed.scheme != "https" or not parsed.hostname:
            raise ValueError("bdpan 返回的授权链接格式异常")
        opener = ["rundll32.exe", "url.dll,FileProtocolHandler", url] if WSL else ["/usr/bin/open", url]
        if subprocess.run(opener, capture_output=True).returncode:
            print("请在可信设备的浏览器打开官方客户端返回的链接：", url)
        else:
            print("已打开百度授权页。")
        input("网页提示授权成功后，回到这里按回车检查授权：")
        data = login()
    if data.get("status") != "authenticated":
        raise RuntimeError("授权尚未完成。可以在网页完成授权后再次打开此入口。")
    label = (Path(__file__).resolve().parent / "service-label").read_text().strip()
    if WSL:
        subprocess.run(["schtasks.exe", "/Run", "/TN", label], check=True, stdout=subprocess.DEVNULL)
    else:
        subprocess.run(["/bin/launchctl", "kickstart", f"gui/{os.getuid()}/{label}"], check=True)
    print("百度网盘已授权，已请求立即运行归档任务。")


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, RuntimeError, KeyError, subprocess.SubprocessError) as error:
        print(f"授权入口未完成：{error}", file=sys.stderr)
        input("按回车关闭。")
        sys.exit(1)
