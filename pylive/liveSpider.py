#!/usr/bin/env python
# -*- coding: utf-8 -*-
# @File     : liveSpider.py
# @Desc     : 直播爬虫（改造版：以聚合 m3u 为候选池，保留原有测速选优逻辑）
#
# 改造要点（2026-12-08）：
#   1. 原聚合源 https://raw.githubusercontent.com/yuanzl77/IPTV/master/live.txt 已 404
#      （该仓库产物不再入库，只在 Actions 里生成，raw 链接必然取不到）
#   2. 改为「多聚合源合并」：Guovin/iptv-api + vbskycn/iptv + iptv-org/iptv
#      单源失效只跳过并告警，不再因一个源挂掉就整任务终止；可用 IPTV_SOURCE 追加自定义源
#   3. 404/403/410 视为永久失效立即切换，不做无意义的 3 次重试
#   4. 解析逻辑抽成纯函数 parsePlaylist，过滤「更新时间」这类伪频道，便于单测
#   5. 每频道候选数上限 maxCandidates=12，避免单频道测速过久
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

# ---------------- 聚合源列表（按顺序回退） ----------------
# 均为公开、每日自动更新的 m3u，格式为 #EXTINF 行 + 下一行播放地址
DEFAULT_SOURCES = [
    ("Guovin/iptv-api", "https://raw.githubusercontent.com/Guovin/iptv-api/gd/output/result.m3u"),
    ("vbskycn/iptv", "https://raw.githubusercontent.com/vbskycn/iptv/master/tv/iptv4.m3u"),
    ("iptv-org/iptv", "https://raw.githubusercontent.com/iptv-org/iptv/master/streams/cn.m3u"),
]

DATE_LIKE = re.compile(r"^\d{4}[-/]\d{1,2}[-/]\d{1,2}")


def norm(s):
    """频道名归一化：忽略大小写、空格、连字符、书名号等"""
    return re.sub(r"[\s\-_·（）()\[\]『』《》]", "", str(s).lower())


def parsePlaylist(text):
    """解析 m3u/txt 播放列表 -> {归一化频道名: [候选地址, ...]}"""
    lines = [x.strip() for x in text.splitlines() if x.strip()]
    index = {}
    entries = 0
    for i, line in enumerate(lines):
        if not line.startswith("#EXTINF"):
            continue
        if i + 1 >= len(lines):
            continue
        url = lines[i + 1]
        if not url.lower().startswith(("http://", "https://")):
            continue
        # 跳过「更新时间」这类用于展示的伪频道
        if "更新时间" in line:
            continue
        name = line.rsplit(",", 1)[-1].strip() if "," in line else ""
        if not name or DATE_LIKE.match(name):
            continue
        tvg_name = ""
        if 'tvg-name="' in line:
            tvg_name = line.split('tvg-name="', 1)[1].split('"', 1)[0]
        for key in {norm(tvg_name), norm(name)}:
            if key:
                bucket = index.setdefault(key, [])
                if url not in bucket:
                    bucket.append(url)
        entries += 1
    return index, entries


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
        # 聚合源（多源回退），可用环境变量 IPTV_SOURCE 覆盖优先级
        self.sources = list(DEFAULT_SOURCES)
        self.usedSource = ""
        self.liveRoomPath = "liveRoom"
        self.maxPage = 3
        self.maxReconnect = 3
        self.maxTsDownloadTimes = 3
        self.reconnect = 0
        self.sleepTime = 1
        self.timeout = 3
        self.maxSize = 1024 * 1024 * 10
        # 每个频道最多测速的候选数，避免单频道耗时过长
        self.maxCandidates = 12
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
    def fetchSource(self, label, url, retries=2):
        """拉取单个聚合源；404/403 视为永久失效，立即放弃，不做无意义重试"""
        for i in range(retries):
            try:
                r = requests.get(url, headers=self.headers, timeout=60, verify=False)
                if r.status_code == 200 and "#EXTINF" in r.text:
                    return r.text
                if r.status_code in (403, 404, 410):
                    JadeLog.WARNING("聚合源[{}]返回 {}，该源已失效，切换下一个".format(label, r.status_code))
                    return None
                JadeLog.WARNING("聚合源[{}]返回异常 status={}，第 {}/{} 次重试".format(
                    label, r.status_code, i + 1, retries))
            except Exception as e:
                JadeLog.WARNING("聚合源[{}]拉取失败({})，第 {}/{} 次重试".format(
                    label, type(e).__name__, i + 1, retries))
            if i + 1 < retries:
                time.sleep(2 * (i + 1))
        return None

    def loadAggregator(self):
        """依次拉取各聚合源并合并索引：单个源失效只跳过，不影响整体；全挂才终止"""
        sources = list(self.sources)
        env = os.environ.get("IPTV_SOURCE", "").strip()
        if env:
            sources.insert(0, ("env:IPTV_SOURCE", env))
        merged = {}
        used = []
        for label, url in sources:
            text = self.fetchSource(label, url)
            if not text:
                continue
            index, entries = parsePlaylist(text)
            if not index:
                JadeLog.WARNING("聚合源[{}]解析后无有效频道，跳过".format(label))
                continue
            added = 0
            for key, urls in index.items():
                bucket = merged.setdefault(key, [])
                for u in urls:
                    if u not in bucket:
                        bucket.append(u)
                        added += 1
            used.append(label)
            JadeLog.INFO("聚合源[{}]加载完成：{} 条地址 / {} 个频道名，新增 {} 条".format(
                label, entries, len(index), added))
        if not merged:
            JadeLog.ERROR("全部聚合源不可用（{} 个），任务终止".format(len(sources)))
            return False
        self.channelIndex = merged
        self.usedSource = " + ".join(used)
        JadeLog.INFO("聚合源合并完成：{} 个源可用，{} 个频道名，{} 条候选地址".format(
            len(used), len(merged), sum(len(v) for v in merged.values())))
        return True

    def getCandidates(self, name):
        """按频道名取候选地址，先精确归一化匹配，再退化为包含匹配"""
        key = norm(name)
        direct = self.channelIndex.get(key)
        if direct:
            return list(dict.fromkeys(direct))[:self.maxCandidates]
        # 退化：包含匹配（应对 "嘉佳卡通卫视" 这类带后缀的写法）
        fuzzy = []
        for k, urls in self.channelIndex.items():
            if key and (key in k or k in key):
                fuzzy.extend(urls)
        return list(dict.fromkeys(fuzzy))[:self.maxCandidates]

    # ---------------- 原有测速逻辑 ----------------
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
            res = requests.get(url, stream=True, verify=False, timeout=self.timeout)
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
        """从聚合源取候选地址，测速选最优"""
        candidates = self.getCandidates(name)
        if not candidates:
            JadeLog.WARNING("频道 {} 在聚合源中无候选地址".format(name))
            return ""
        return self.selectBestUrl(name, candidates)

    def run(self):
        if not self.loadAggregator():
            JadeLog.ERROR("聚合源不可用，任务终止")
            JadeLog.release()
            return False
        self.getSearchResult()
        JadeLog.release()
        return True
