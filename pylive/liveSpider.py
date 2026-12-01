8#!/usr/bin/env python
# -*- coding: utf-8 -*-
# @File     : liveSpider.py
# @Desc     : 直播爬虫（改造版：以聚合 m3u 为候选池，保留原有测速选优逻辑）
#
# 改造要点（2026-12-01）：
#   1. 原版直接爬 tonkiang.us，站点接口与页面结构已全部变更，抓不到任何数据：
#        - 搜索接口由 POST "/" (seerch) 改为 GET /iptvs.php?page=N&iphone16=...
#        - 结果页 class 由 resultplus 改为 result
#        - m3u8 链接移入 channellist.html 二级页，且该页为需完整域名+端口的工具页，无法直取
#   2. 改为从 GitHub Pages 上的聚合 m3u 拉候选地址（每频道 3~10 个），再沿用原逻辑测速/分辨率选最优
#   3. 原 headers 中硬编码 host / 过期 Cookie 已移除
import os
import re
import time
import json
import threading
import requests
from m3u8 import M3U8
from jade import JadeLogging, CreateSavePath
from pylive.mp4Info import Mp4Info

requests.packages.urllib3.disable_warnings()
JadeLog = JadeLogging("log", Level="INFO")


def norm(s):
    """频道名归一化：忽略大小写、空格、连字符、书名号等"""
    return re.sub(r"[\s\-_·（）()\[\]『』《》]", "", str(s).lower())


class MyThread(threading.Thread):
    def __init__(self, target, args=()):
        super(MyThread, self).__init__()
        self.target = target
        self.args = args
        self.result = None

    def run(self):
        self.result = self.target(*self.args)


class LiveSpider(object):
    def __init__(self):
        # 聚合源：GitHub Pages 静态 m3u，无需鉴权、无反爬
        self.siteUrl = "https://iptv-org.github.io/iptv/index.m3u",
        "https://iptv-org.github.io/iptv/countries/cn.m3u",
        "https://iptv-org.github.io/iptv/languages/zho.m3u",
        self.liveRoomPath = "liveRoom"
        self.maxPage = 3
        self.maxReconnect = 3
        self.maxTsDownloadTimes = 3
        self.reconnect = 0
        self.sleepTime = 1
        self.timeout = 3
        self.maxSize = 1024 * 1024 * 10
        # 测速阈值(MB/s)，低于此值视为"不达标"，但会走最快地址兜底
        self.minSpeed = 0.5
        self.headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                          "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
            "Accept": "text/plain,text/html,*/*",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        }
        self.tmpPath = CreateSavePath("tmp")
        self.saveJsonPath = CreateSavePath("json")
        self.saveLivePath = CreateSavePath("live")
        self.saveXmlPath = CreateSavePath("xml")
        self.sortKeys = ["央视", "卫视", "安徽频道", "港澳台"]
        # 聚合源索引：归一化频道名 -> [候选 url, ...]
        self.channelIndex = {}
        # 缺失频道，便于排查
        self.missingChannels = []
        super().__init__()

    # ---------------- 聚合源加载 ----------------

    def loadAggregator(self, retries=3):
        """拉取聚合 m3u，建立 频道名 -> 候选地址 索引（带重试，源站偶发超时）"""
        res = None
        for i in range(retries):
            try:
                r = requests.get(self.siteUrl, headers=self.headers, timeout=60)
                if r.status_code == 200 and "#EXTINF" in r.text:
                    res = r
                    break
                JadeLog.WARNING("聚合源返回异常 status={}，第 {}/{} 次重试".format(r.status_code, i + 1, retries))
            except Exception as e:
                JadeLog.WARNING("聚合源拉取失败({})，第 {}/{} 次重试".format(type(e).__name__, i + 1, retries))
            time.sleep(3 * (i + 1))
        if res is None:
            JadeLog.ERROR("聚合源不可用，{} 次尝试均失败".format(retries))
            return False

        lines = [x.strip() for x in res.text.splitlines() if x.strip()]
        entries = 0
        for i, line in enumerate(lines):
            if not line.startswith("#EXTINF"):
                continue
            if i + 1 >= len(lines):
                continue
            url = lines[i + 1]
            if not url.lower().startswith(("http://", "https://")):
                continue
            name = line.rsplit(",", 1)[-1].strip()
            tvg_name = ""
            if 'tvg-name="' in line:
                tvg_name = line.split('tvg-name="')[1].split('"')[0]
            for key in {norm(tvg_name), norm(name)}:
                if key:
                    self.channelIndex.setdefault(key, []).append(url)
            entries += 1
        JadeLog.INFO("聚合源加载完成：{} 条有效地址，{} 个频道名".format(entries, len(self.channelIndex)))
        return True

    def getCandidates(self, name):
        """按频道名取候选地址，先精确归一化匹配，再退化为包含匹配"""
        key = norm(name)
        direct = self.channelIndex.get(key)
        if direct:
            return list(dict.fromkeys(direct))
        # 退化：包含匹配（应对 "嘉佳卡通卫视" 这类带后缀的写法）
        fuzzy = []
        for k, urls in self.channelIndex.items():
            if key and (key in k or k in key):
                fuzzy.extend(urls)
        return list(dict.fromkeys(fuzzy))

    # ---------------- 原有测速逻辑（保持不变） ----------------

    def sortFileList(self, fileList):
        newFileList = []
        for key in self.sortKeys:
            for fileName in fileList:
                if key in fileName:
                    newFileList.append(fileName)
                    break
        return newFileList

    def getSearchResult(self):
        fileList = self.sortFileList(os.listdir(self.liveRoomPath))
        playJson = {}
        playObj = {}
        index = 1
        for fileName in fileList:
            playList = []
            with open(os.path.join(self.liveRoomPath, fileName), "rb") as f:
                fileName = fileName.split(".")[0]
                contentList = f.readlines()
            for content in contentList:
                name = str(content, encoding="utf-8").strip()
                if not name:
                    continue
                playUrl = self.spiderSearch(name)
                if len(playUrl.strip()) > 0:
                    playJson[name.lower()] = playUrl
                    writeContent = ('#EXTINF:-1 tvg-id="{}" tvg-name="{}" tvg-logo="{}" group-title="{}",{}'
                                    '\n{}\n').format(
                        index, name,
                        "https://epg.112114.xyz/logo/{}.png".format(name), fileName,
                        name, playUrl)
                    playList.append(writeContent)
                    index = index + 1
                else:
                    self.missingChannels.append("{}({})".format(name, fileName))
            playObj[fileName] = playList

        if len(playObj.keys()) > 0:
            with open(os.path.join(self.saveLivePath, "live.txt"), "wb") as f1:
                f1.write("#EXTM3U\n".encode("utf-8"))
                for key in playObj.keys():
                    for playUrl in playObj[key]:
                        f1.write(playUrl.encode("utf-8"))
            with open(os.path.join(self.saveJsonPath, "live.json"), "wb") as f2:
                f2.write(json.dumps(playJson, indent=4, ensure_ascii=False).encode("utf-8"))
        JadeLog.INFO("产出完成：有效频道 {} 个，缺失 {} 个".format(len(playJson), len(self.missingChannels)))
        if self.missingChannels:
            JadeLog.WARNING("缺失频道: {}".format(", ".join(self.missingChannels)))

    def m3u8Get(self, url):
        try:
            res = requests.get(url, stream=True, timeout=self.timeout, verify=False)
            for chunk in res.iter_content(chunk_size=2048):
                if chunk:
                    res.close()
                    return chunk
            return None
        except Exception as e:
            JadeLog.ERROR("播放链接为:{},请求失败".format(url))
            return None

    def tsGet(self, url):
        try:
            start = time.time()
            res = requests.get(url, stream=True, verify=False)
            res.raise_for_status()
            body = []
            for chunk in res.iter_content(1024):
                body.append(chunk)
                if time.time() > (start + self.timeout):
                    break
            return b''.join(body)
        except Exception as e:
            JadeLog.ERROR("Get请求失败,失败原因为:{}".format(e))
            return None

    def downloadTsUrl(self, segments):
        startTime = time.time()
        totalSize = 0
        index = 1
        mp4Info = None
        for segment in segments:
            downloadStartTime = time.time()
            data = self.tsGet(segment.absolute_uri)
            use_time = time.time() - downloadStartTime
            if data is not None and use_time < 5:
                mp4Info = Mp4Info(data)
                totalSize = totalSize + len(data)
                index = index + 1
                if index > self.maxTsDownloadTimes:
                    break
            else:
                return 0, 0, "0*0"
        if mp4Info is None:
            return 0, 0, "0*0"
        totalTime = time.time() - startTime
        averageSpeed = totalSize / totalTime / (1024 * 1024)
        return averageSpeed, mp4Info.videoWidth * mp4Info.videoWidth, mp4Info.aspect

    def downloadLiveUrl(self, m3u8Url):
        startTime = time.time()
        try:
            res = requests.get(m3u8Url, stream=True, timeout=self.timeout, verify=False)
            data = b""
            for chunk in res.iter_content(chunk_size=1024 * 1024):
                if chunk:
                    data = data + chunk
                if len(data) >= self.maxSize:
                    res.close()
                    break
            mp4Info = Mp4Info(data)
            averageSpeed = len(data) / (time.time() - startTime) / (1024 * 1024)
            return averageSpeed, mp4Info.videoWidth * mp4Info.videoWidth, mp4Info.aspect
        except Exception:
            return 0, 0, "0*0"

    def downloadM3U8Url(self, m3u8Url):
        res = self.m3u8Get(m3u8Url)
        try:
            if res:
                if b"EXTM3U" in res:
                    m3u8Object = M3U8(str(res, encoding="utf-8"), base_uri=m3u8Url.rsplit('/', 1)[0])
                    if 0 < len(m3u8Object.segments) < 10:
                        return self.downloadTsUrl(m3u8Object.segments)
                    else:
                        return 0, 0, "0*0"
                else:
                    return self.downloadLiveUrl(m3u8Url)
            else:
                return 0, 0, "0*0"
        except Exception:
            return 0, 0, "0*0"

    def selectBestUrl(self, name, m3u8List):
        maxQulity = 0
        maxQulityUrl = ""
        startTime = time.time()
        threadList = []
        bestSpeed = 0
        bestAspect = ""
        # 兜底：记录"有速度但未达阈值"的最快地址，避免整频道被判空
        fallbackSpeed = 0
        fallbackUrl = ""
        fallbackAspect = ""
        for m3u8Url in m3u8List:
            mythread = MyThread(self.downloadM3U8Url, args=(m3u8Url,))
            mythread.start()
            threadList.append((mythread, m3u8Url))
        for (thread, m3u8Url) in threadList:
            thread.join()
            speed, resolution, aspect = thread.result
            if speed > 0:
                JadeLog.INFO("播放连接为:{},速度为:{}MB/s,分辨率为:{}".format(m3u8Url, ("%.2f" % speed), aspect))
                if speed > fallbackSpeed:
                    fallbackSpeed = speed
                    fallbackUrl = m3u8Url
                    fallbackAspect = aspect
            else:
                JadeLog.WARNING("播放连接为:{},资源失效".format(m3u8Url))
            if speed > self.minSpeed:
                if resolution * speed > maxQulity:
                    maxQulity = resolution * speed
                    maxQulityUrl = m3u8Url
                    bestSpeed = speed
                    bestAspect = aspect
        if not maxQulityUrl and fallbackUrl:
            maxQulityUrl = fallbackUrl
            bestSpeed = fallbackSpeed
            bestAspect = fallbackAspect
            JadeLog.WARNING("名称:{},无地址达到 {}MB/s 阈值，取最快地址兜底".format(name, self.minSpeed))
        JadeLog.INFO("名称为:{},最优播放链接为:{},速度为:{}MB/s,分辨率为:{},耗时:{}s".format(
            name, maxQulityUrl, ("%.2f" % bestSpeed), bestAspect, ("%.2f" % (time.time() - startTime))))
        return maxQulityUrl

    # ---------------- 改造后的搜索入口 ----------------

    def spiderSearch(self, name):
        """从聚合源取候选地址，测速选最优（不再依赖 tonkiang 接口）"""
        candidates = self.getCandidates(name)
        if not candidates:
            JadeLog.WARNING("频道 {} 在聚合源中无候选地址".format(name))
            return ""
        return self.selectBestUrl(name, candidates)

    def run(self):
        if not self.loadAggregator():
            JadeLog.ERROR("聚合源不可用，任务终止")
            JadeLog.release()
            return
        self.getSearchResult()
        JadeLog.release()
