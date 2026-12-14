"""全局 AI 知识库管理：纯文档存储、PDF/DOCX/URL 解析、养殖污水处理行业初始包与 Agent 查库工具。"""

import base64
import io
import json
import re
import uuid
import xml.etree.ElementTree as ET
import zipfile
import zlib
from datetime import UTC, datetime
from html.parser import HTMLParser
from typing import Any, Literal
from urllib.parse import urlparse

import httpx
from pydantic import BaseModel, Field

KB_DOCS_REDIS_KEY = "hetu:v2:ai:kb:docs"
KB_SEEDED_REDIS_KEY = "hetu:v2:ai:kb:seeded"
KB_SEED_VERSION = "v3"

KbSourceType = Literal["text", "file", "url"]
KbReadMode = Literal["pinned", "tool"]

KB_CATEGORIES: tuple[str, ...] = ("工艺与量程", "排放标准", "应急 SOP", "设备手册", "其他")


class KbDocRecord(BaseModel):
    id: str
    title: str
    summary: str = ""
    category: str = "工艺与量程"
    source_type: KbSourceType = "text"
    source_meta: str = ""
    source_url: str = ""
    site_ids: list[int] = Field(default_factory=list)
    mode: KbReadMode = "tool"
    content: str
    chars: int = 0
    hits: int = 0
    recent_agents: list[str] = Field(default_factory=list)
    enabled: bool = True
    updated_at: str = ""


class KbDocCreateIn(BaseModel):
    title: str = Field(..., min_length=1, max_length=200)
    summary: str = Field(default="", max_length=400)
    category: str = Field(default="工艺与量程", max_length=32)
    source_type: KbSourceType = "text"
    source_meta: str = Field(default="", max_length=300)
    source_url: str = Field(default="", max_length=1000)
    site_ids: list[int] = Field(default_factory=list)
    mode: KbReadMode = "tool"
    content: str = Field(..., min_length=1, max_length=200000)
    enabled: bool = True


class KbDocUpdateIn(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=200)
    summary: str | None = Field(default=None, max_length=400)
    category: str | None = Field(default=None, max_length=32)
    site_ids: list[int] | None = None
    mode: KbReadMode | None = None
    content: str | None = Field(default=None, min_length=1, max_length=200000)
    enabled: bool | None = None


class KbUrlFetchIn(BaseModel):
    url: str = Field(..., min_length=8, max_length=1000)


class KbFileParseIn(BaseModel):
    filename: str = Field(..., min_length=1, max_length=255)
    content_base64: str = Field(..., min_length=1)


class KbParsedPreviewOut(BaseModel):
    ok: bool
    title: str = ""
    content: str = ""
    chars: int = 0
    source_meta: str = ""
    warning: str = ""
    error: str = ""


class KbSearchHitOut(BaseModel):
    doc_id: str
    title: str
    category: str
    mode: KbReadMode
    site_ids: list[int]
    score: int
    snippet: str


class KbTestQueryIn(BaseModel):
    query: str = Field(..., min_length=1, max_length=300)
    site_id: int | None = None


class KbTestQueryOut(BaseModel):
    query: str
    site_id: int | None = None
    pinned_docs: list[str] = Field(default_factory=list)
    hits: list[KbSearchHitOut] = Field(default_factory=list)


class KbListOut(BaseModel):
    total: int
    enabled_count: int
    pinned_count: int
    pinned_chars: int
    total_hits: int
    docs: list[KbDocRecord] = Field(default_factory=list)


# ─────────────────────────────────────────────────────────────
# 养殖污水处理行业初始化参考知识包（首次访问自动种子化）
# ─────────────────────────────────────────────────────────────

DEFAULT_INDUSTRY_DOCS: list[dict[str, Any]] = [
    {
        "id": "KB-001",
        "title": "养殖污水处理全流程工艺参数、池体量程与仪表控制红线总表",
        "summary": "覆盖格栅/调节池/厌氧/缺氧/好氧/二沉/总排口全工艺段仪表量程、目标区间、告警红线及典型 HRT/MLSS/SV30 控制指标。",
        "category": "工艺与量程",
        "source_type": "text",
        "source_meta": "养殖污水处理行业工艺基线（v2 完整版 · 可按单站池体参数补充覆盖）",
        "site_ids": [],
        "mode": "pinned",
        "content": (
            "# 养殖污水处理全流程工艺参数、池体量程与仪表控制红线总表\n\n"
            "> 适用原则：若某站点单独维护了《单站池体尺寸与仪表量程表》，优先按单站文档取值；未单独配置时严格参考本总表设定卡片量程 (`min~max`)、工艺目标区间 (`safeMin~safeMax`) 及告警研判口径。\n\n"
            "## 一、全流程在线仪表量程与工艺目标红线表\n\n"
            "| 工艺单元 | 监测点位 | 常规仪表量程 (min~max) | 工艺目标区间 (safeMin~safeMax) | 运行告警红线 | 核心工艺说明 |\n"
            "| :--- | :--- | :--- | :--- | :--- | :--- |\n"
            "| 集水井 / 格栅池 | 集水井液位 | 0 ~ 4.0 m | 0.8 ~ 2.5 m | > 3.2 m 溢流 / < 0.5 m 防干转 | 联锁提升泵高开低停 |\n"
            "| 调节池 | 调节池液位 | 0 ~ 4.5 m | 1.2 ~ 3.2 m | > 3.8 m 高液位 / < 0.8 m 低液位 | 需结合本厂池体有效水深；兼顾冲栏高峰调蓄 |\n"
            "| 调节池 | 调节池 pH | 0 ~ 14 | 6.5 ~ 8.5 | < 6.0 或 > 9.0 | 预防消毒剂/清洗酸碱水冲击生化段 |\n"
            "| 厌氧 / 水解酸化池 | 厌氧池 pH | 0 ~ 14 | 6.8 ~ 7.5 | < 6.4 酸化预警 / > 8.0 | 产甲烷菌最适 pH 6.8~7.4，低于 6.2 易酸败 |\n"
            "| 厌氧 / 水解酸化池 | 厌氧池 ORP | -600 ~ +200 mV | -420 ~ -250 mV | > -150 mV 厌氧度不足 | 水解酸化段可控制在 -200 ~ -100 mV |\n"
            "| 厌氧 / 水解酸化池 | 厌氧池温度 | 0 ~ 55 ℃ | 25 ~ 38 ℃ | < 15 ℃ 效率骤降 / > 42 ℃ 抑制 | 中温厌氧最适 35±2 ℃ |\n"
            "| 一级 / 二级缺氧池 | 缺氧池 DO | 0 ~ 4.0 mg/L | 0.2 ~ 0.5 mg/L | > 0.8 mg/L 抑制反硝化 | 需严格控制内回流液携带的溶解氧 |\n"
            "| 一级 / 二级缺氧池 | 缺氧池 ORP | -300 ~ +200 mV | -150 ~ -50 mV | > +50 mV 缺氧反硝化受阻 | 同步参考出水总氮变化 |\n"
            "| 一级 / 二级缺氧池 | 缺氧池温度 | 0 ~ 50 ℃ | 15 ~ 35 ℃ | < 12 ℃ 脱氮速率大幅下降 | 冬季需提高污泥浓度与泥龄 |\n"
            "| 一级 / 二级好氧池 | 好氧池 DO | 0 ~ 8.0 mg/L | 2.0 ~ 4.0 mg/L | < 1.5 mg/L 硝化受阻 / > 5.0 过曝气 | 前端负荷高可 2.0~3.0，末端稳定在 2.5~4.0 |\n"
            "| 一级 / 二级好氧池 | 好氧池 pH | 0 ~ 14 | 6.8 ~ 8.2 | < 6.5 碱度不足 / > 8.6 | 养殖废水氨氮高，硝化强耗碱，重点防末端 pH 偏低 |\n"
            "| 一级 / 二级好氧池 | 好氧池温度 | 0 ~ 50 ℃ | 15 ~ 35 ℃ | < 12 ℃ 硝化菌活性显著下降 | < 12 ℃ 时按 GB 18918 氨氮控制需留余量 |\n"
            "| 曝气系统 | 罗茨风机频率 | 0 ~ 50 Hz | 30 ~ 46 Hz | < 25 Hz 散热差 / > 49 Hz 满载 | 结合出口风压与电机电流联动判断 |\n"
            "| 总排口 | 出水 COD | 0 ~ 500 mg/L | 0 ~ 120 mg/L | > 150 mg/L（农灌/地方）/ > 400（GB 18596） | 具体上限以本厂环评批复标准为准 |\n"
            "| 总排口 | 出水氨氮 (NH3-N) | 0 ~ 100 mg/L | 0 ~ 25 mg/L | > 35 mg/L（严控）/ > 80（GB 18596） | 高氨氮养殖废水核心考核指标 |\n"
            "| 总排口 | 出水总磷 (TP) | 0 ~ 20 mg/L | 0 ~ 4.0 mg/L | > 5.0 mg/L / > 8.0（GB 18596） | 生物除磷 + PAC 化学除磷协同控制 |\n"
            "| 总排口 | 出水总氮 (TN) | 0 ~ 120 mg/L | 0 ~ 40 mg/L | > 60 mg/L（视地方标准） | 重点关注内回流比与碳氮比 (C/N) |\n"
            "| 总排口 | 出水 pH | 0 ~ 14 | 6.5 ~ 8.5 | < 6.0 或 > 9.0 | 国标排放红线 6.0~9.0 |\n"
            "| 总排口 | 瞬时流量 | 0 ~ 100 m³/h | 按站点设计规模 | 突降为 0 或持续超设计值 120% | 核对提升泵运行台数与电磁流量计状态 |\n\n"
            "## 二、A/O 与 A²/O 生化工艺关键运行参数基线\n\n"
            "- **水力停留时间 (HRT)**：调节池 12~24 h；厌氧池（UASB/黑膜）3~7 d；缺氧池 8~16 h；好氧池 18~36 h；二沉池 2.5~4.0 h。\n"
            "- **污泥浓度 (MLSS)**：好氧池常规控制在 3,000 ~ 5,000 mg/L；冬季低温（< 15 ℃）可提升至 4,500 ~ 6,000 mg/L 以维持足够硝化菌总量。\n"
            "- **污泥沉降比 (SV30) 与 SVI**：正常 SV30 为 25% ~ 45%，SVI 为 80 ~ 130 mL/g；SVI > 150 mL/g 提示污泥膨胀风险。\n"
            "- **回流比控制**：污泥外回流比 50% ~ 100%；硝化液内回流比 200% ~ 400%（养殖高氨氮废水建议 ≥ 300% 以同时保障脱氮与碱度回收）。\n"
            "- **污泥龄 (SRT)**：为确保亚硝化菌和硝化菌稳定生长，好氧段泥龄应控制在 15 ~ 25 天（冬季可延长至 25 ~ 35 天）。\n"
        ),
    },
    {
        "id": "KB-002",
        "title": "养殖污水处理国家与地方排放及回用标准汇编（GB 18596 / GB 5084 / GB 18918）",
        "summary": "完整收录 GB 18596 畜禽养殖排放标准、GB 5084 农田灌溉水质标准、GB 18918 城镇污水标准及水产尾水地方标准限值与巡检达标口径。",
        "category": "排放标准",
        "source_type": "text",
        "source_meta": "环保法规与标准汇编（v2 完整版）",
        "site_ids": [],
        "mode": "tool",
        "content": (
            "# 养殖污水处理常用国家与地方排放及回用标准汇编\n\n"
            "## 一、畜禽养殖业污染物排放标准（GB 18596-2001）\n\n"
            "适用于规模化畜禽养殖场、养殖小区水污染物直接排放控制（表 5：集约化畜禽养殖业水污染物最高允许日均排放浓度）。\n\n"
            "| 污染物控制项目 | 最高允许日均排放浓度 | 单位 | 运维关注要点 |\n"
            "| :--- | :--- | :--- | :--- |\n"
            "| 五日生化需氧量 (BOD5) | 150 | mg/L | 反映可生化有机物残留 |\n"
            "| 化学需氧量 (COD_Cr) | 400 | mg/L | 地方严控区/环保批复常要求 ≤ 100~150 mg/L |\n"
            "| 悬浮物 (SS) | 200 | mg/L | 与二沉池沉淀及絮凝效果直接相关 |\n"
            "| 氨氮 (NH3-N) | 80 | mg/L | 养殖废水最易超标项，地方常要求 ≤ 15~35 mg/L |\n"
            "| 总磷 (TP，以 P 计) | 8.0 | mg/L | 需生物除磷 + PAC 化学辅助除磷 |\n"
            "| 粪大肠菌群数 | 1,000 | 个/100mL | 末端需次氯酸钠或紫外消毒 |\n"
            "| 蛔虫卵 | 2.0 | 个/L | 需足够沉淀时间与固液分离 |\n"
            "| pH（常规环保管控） | 6.0 ~ 9.0 | 无量纲 | 严防硝化耗碱导致出水 pH < 6.0 |\n\n"
            "### 最高允许排水量基准（GB 18596 表 4）\n"
            "- **生猪（每百头·天）**：冬季 1.2 m³，夏季 1.8 m³（干清粪工艺）；水冲粪工艺严禁直接外排。\n"
            "- **肉鸡/蛋鸡（每千只·天）**：冬季 0.5 m³，夏季 0.7 m³。\n"
            "- **奶牛/肉牛（每百头·天）**：冬季 17 m³，夏季 20 m³。\n\n"
            "## 二、农田灌溉水质标准（GB 5084-2021）\n\n"
            "适用于养殖废水经厌氧+生化+氧化塘稳定化处理后用于农田还田、林地灌溉资源化利用的站点。\n\n"
            "| 基本控制项目 | 水作（水稻等） | 旱作（玉米/小麦等） | 加工/烹调蔬菜 | 生食蔬菜 | 单位 |\n"
            "| :--- | :--- | :--- | :--- | :--- | :--- |\n"
            "| 五日生化需氧量 (BOD5) | ≤ 60 | ≤ 100 | ≤ 40 | ≤ 15 | mg/L |\n"
            "| 化学需氧量 (COD_Cr) | ≤ 150 | ≤ 200 | ≤ 100 | ≤ 60 | mg/L |\n"
            "| 悬浮物 (SS) | ≤ 80 | ≤ 100 | ≤ 60 | ≤ 15 | mg/L |\n"
            "| 阴离子表面活性剂 (LAS) | ≤ 5.0 | ≤ 8.0 | ≤ 5.0 | ≤ 5.0 | mg/L |\n"
            "| 水温 | ≤ 35 | ≤ 35 | ≤ 35 | ≤ 35 | ℃ |\n"
            "| pH | 5.5 ~ 8.5 | 5.5 ~ 8.5 | 5.5 ~ 8.5 | 5.5 ~ 8.5 | 无量纲 |\n"
            "| 全盐量（非盐碱土地区） | ≤ 1,000 | ≤ 1,000 | ≤ 1,000 | ≤ 1,000 | mg/L |\n"
            "| 氯化物 | ≤ 350 | ≤ 350 | ≤ 350 | ≤ 350 | mg/L |\n"
            "| 硫化物 | ≤ 1.0 | ≤ 1.0 | ≤ 1.0 | ≤ 1.0 | mg/L |\n"
            "| 粪大肠菌群数 | ≤ 40,000 | ≤ 40,000 | ≤ 20,000 | ≤ 10,000 | MPN/L |\n\n"
            "## 三、城镇污水处理厂污染物排放标准（GB 18918-2002，严控区/深度处理参考）\n\n"
            "| 污染物项目 | 一级 A 标准 | 一级 B 标准 | 备注 |\n"
            "| :--- | :--- | :--- | :--- |\n"
            "| COD_Cr (mg/L) | ≤ 50 | ≤ 60 | 深度处理需配合芬顿/臭氧/活性炭 |\n"
            "| BOD5 (mg/L) | ≤ 10 | ≤ 20 | — |\n"
            "| SS (mg/L) | ≤ 10 | ≤ 20 | 需高效沉淀池或滤布滤池 |\n"
            "| 氨氮 (NH3-N) (mg/L) | ≤ 5 (8) | ≤ 8 (15) | 括号外为水温 >12 ℃ 控制值，括号内为 ≤12 ℃ 控制值 |\n"
            "| 总氮 (TN) (mg/L) | ≤ 15 | ≤ 20 | 需两级 A/O 或反硝化深床滤池 |\n"
            "| 总磷 (TP) (mg/L) | ≤ 0.5 | ≤ 1.0 | 需精准 PAC 化学除磷 |\n"
            "| pH | 6.0 ~ 9.0 | 6.0 ~ 9.0 | — |\n\n"
            "## 四、淡水池塘水产养殖尾水地方排放标准（典型参考）\n\n"
            "- **一级标准（排入重点保护水域）**：pH 6.0~9.0，SS ≤ 50 mg/L，高锰酸盐指数 ≤ 15 mg/L（或 COD ≤ 50 mg/L），总磷 ≤ 0.5 mg/L，总氮 ≤ 3.0~4.0 mg/L。\n"
            "- **二级标准（排入一般水域）**：pH 6.0~9.0，SS ≤ 100 mg/L，高锰酸盐指数 ≤ 25 mg/L（或 COD ≤ 80 mg/L），总磷 ≤ 1.0 mg/L，总氮 ≤ 5.0~6.0 mg/L。\n\n"
            "## 五、在线监测与巡检达标核算口径\n\n"
            "1. **瞬时超限 vs 日均达标**：环保执法通常以 24h 日均值或有效小时均值判定是否超标，但运维巡检 Summary 必须同时列出「超限次数、超限占比、峰值出现时刻与持续时长」，提前 12~24 小时预警。\n"
            "2. **在线仪表比对**：每周至少开展 1 次手工水样与在线 COD/氨氮/pH/DO 仪表比对，pH 偏差应 ≤ ±0.5，DO 偏差应 ≤ ±0.3 mg/L，COD/氨氮相对误差应 ≤ ±15%。\n"
        ),
    },
    {
        "id": "KB-003",
        "title": "养殖污水生化系统核心异常（DO / pH / ORP / 污泥膨胀 / 泡沫）现场排查 SOP",
        "summary": "针对好氧池 DO 骤降或过曝气、高氨氮硝化耗碱致 pH 跌破 6.5、缺氧池 ORP 偏高、二沉池跑泥膨胀与生物泡沫的完整现场排查与应急处置 SOP。",
        "category": "应急 SOP",
        "source_type": "text",
        "source_meta": "运维标准化作业程序（v2 完整版）",
        "site_ids": [],
        "mode": "tool",
        "content": (
            "# 养殖污水生化系统核心异常现场排查与应急处置 SOP\n\n"
            "## 一、好氧池溶解氧（DO）骤降（< 1.5 mg/L）排查与处置\n\n"
            "### 1. 现象与危害\n"
            "- 一级或二级好氧池 DO 连续 30 分钟以上低于 1.5 mg/L，甚至跌至 0.5 mg/L 以下。\n"
            "- 危害：硝化菌活性迅速受抑制，4~8 小时内出水氨氮明显反弹；长期低氧易诱发丝状菌膨胀与池面发黑发臭。\n\n"
            "### 2. 四步排查顺序\n"
            "1. **核对曝气风机与风管系统**：\n"
            "   - 查看罗茨鼓风机运行频率、出口压力表与电机运行电流。\n"
            "   - 若频率已达 48~50 Hz 但压力偏高（> 额定压头 15%），排查曝气支管阀门开度、止回阀卡滞或微孔曝气盘结垢堵塞；\n"
            "   - 若频率正常但电流明显偏低、池面气泡稀疏，检查风机皮带打滑/断裂、空滤严重堵塞或池底主风管接头脱落漏气。\n"
            "2. **核对进水有机/氨氮冲击负荷**：\n"
            "   - 联动查看调节池液位曲线与提升泵流量。养殖场集中冲栏、清粪或厌氧池排渣异常会瞬间带来高 COD/高氨氮冲击，耗氧速率翻倍。\n"
            "   - 处置：立即启用备用风机或上调频率至 45~48 Hz，同时将提升泵流量下调 20%~30%，利用调节池缓冲削峰。\n"
            "3. **核对污泥浓度（MLSS）与泥龄**：\n"
            "   - 检测 SV30 与 MLSS，若长期未排泥导致 MLSS > 6,500 mg/L，内源呼吸耗氧剧增，需启动污泥脱水机有序排泥。\n"
            "4. **校验 DO 探头真实性**：\n"
            "   - 若曲线呈阶梯状骤跌、长时间直线死值或与相邻池体读数严重背离，现场取出荧光法 DO 探头，用软布擦拭膜帽生物膜，置于空气中校验饱和溶解氧（20 ℃ 约 9.0 mg/L）。\n\n"
            "## 二、好氧池 DO 持续偏高（> 5.0 mg/L）处置\n\n"
            "- **危害**：过曝气导致活性污泥絮体被打碎（二沉池出水带细小浮渣、SS 与 COD 升高）、硝化液内回流夹带大量溶解氧破坏缺氧池反硝化环境，同时造成吨水电耗飙升 20%~40%。\n"
            "- **处置**：按每次 2~3 Hz 阶梯下调罗茨风机变频频率，观察 30 分钟稳定在 2.5~3.5 mg/L；若进水长期低负荷，可采取间歇曝气或关闭部分曝气支管。\n\n"
            "## 三、好氧池末端 pH 偏低（< 6.5）应急处置（养殖废水高频痛点）\n\n"
            "### 1. 工艺机理与定量核算\n"
            "- 养殖废水氨氮浓度高（常见 300~1,200 mg/L），好氧硝化每氧化 **1 mg 氨氮** 理论上消耗 **7.14 mg 碱度（以 CaCO3 计）**。\n"
            "- 当进水碱度不足或内回流停运时，好氧池末端 pH 会快速跌破 6.5；一旦 pH < 6.0，硝化反应几乎完全停止，出水氨氮暴涨。\n\n"
            "### 2. 应急处置步骤\n"
            "1. **优先检查硝化液内回流泵**：反硝化每还原 1 mg 硝态氮可回收 **3.57 mg 碱度**（抵消约 50% 硝化耗碱）；确认内回流泵运转正常且回流比 ≥ 250%。\n"
            "2. **立即补投碱度药剂**：在好氧池前端或配水井投加 **碳酸钠（纯碱 Na2CO3）** 或 **氢氧化钠（液碱/片碱）**，将好氧池末端 pH 回调并稳定在 **7.0 ~ 7.8**。\n"
            "   - 参考投加估算：每补充 100 mg/L 碱度（以 CaCO3 计），需投加纯碱约 **106 g/m³**，或折纯片碱约 **80 g/m³**（纯碱缓冲性更好，不易 pH 过冲，现场优先推荐纯碱）。\n"
            "3. **复核 pH 探头**：用便携式 pH 计现场实测对比，偏差 > 0.5 时执行 6.86 / 9.18 两点校准。\n\n"
            "## 四、二沉池翻泥、跑泥与污泥膨胀排查\n\n"
            "| 异常现象 | 常见成因 | 快速鉴别方法 | 现场处置措施 |\n"
            "| :--- | :--- | :--- | :--- |\n"
            "| 大块黑色/灰褐色污泥上浮带气泡 | 二沉池反硝化浮泥（缺氧反硝化产 N2） | 捞起泥块有细小气泡、无明显臭味 | 提高污泥外回流比（缩短污泥在二沉池停留时间）、检查刮泥机是否卡滞、优化前端反硝化彻底度 |\n"
            "| 出水浑浊、悬浮细小棕黄色碎泥 | 过曝气污泥解体或污泥老化 | SV30 沉降极快但上清液浑浊 | 降低好氧池 DO 至 2.0~3.0 mg/L，适当增加排泥更新污泥 |\n"
            "| 泥水界面不断升高、SV30 > 60% | 丝状菌污泥膨胀 | 沉降极慢、泥面蓬松、SVI > 150 mL/g | 纠正低 DO / 低 pH / 营养失衡；应急可在回流污泥槽投加适量 PAC（20~50 mg/L）助沉 |\n\n"
            "## 五、生物池异常泡沫鉴别与处置\n\n"
            "1. **白色松散泡沫**：多见于系统调试启动期或进水含大量消毒剂/表面活性剂，属于负荷偏高或污泥浓度不足；通过减少排泥提高 MLSS、水枪喷淋消泡处置。\n"
            "2. **棕褐色粘稠厚泡沫**：污泥老化、泥龄过长或进水油脂/粪渣过多（固液分离不彻底）；立即加强排泥、排查固液分离机筛网并适当开启水喷淋。\n"
        ),
    },
    {
        "id": "KB-004",
        "title": "高浓度高氨氮养殖污水出水 COD / 氨氮 / 总氮 / 总磷超标处置与季节运行指南",
        "summary": "系统分析养殖污水出水 COD、氨氮、总氮、总磷超标的工艺根因、C/N 碳源投加估算、游离氨抑制阈值及冬夏极端工况调优策略。",
        "category": "应急 SOP",
        "source_type": "text",
        "source_meta": "生化工艺深度调优指南（v2 完整版）",
        "site_ids": [],
        "mode": "tool",
        "content": (
            "# 养殖污水出水 COD / 氨氮 / 总氮 / 总磷超标处置与季节运行指南\n\n"
            "## 一、出水氨氮 (NH3-N) 超标深度排查\n\n"
            "养殖废水典型特征为「高 COD、高氨氮、高悬浮物、水质波动大」，出水氨氮超标按以下 5 项逐一核查：\n\n"
            "1. **DO 与 pH 双底线**：好氧段 DO 必须稳定 ≥ 2.0 mg/L，末端 pH 必须 ≥ 6.8；任意一项跌破底线都会直接中断硝化。\n"
            "2. **游离氨 (FA) 与游离亚硝酸 (FNA) 抑制**：\n"
            "   - 当好氧池前端氨氮很高且 pH > 8.2、水温 > 25 ℃ 时，游离氨 (FA) 浓度急剧上升；**FA > 10~15 mg/L** 会强烈抑制亚硝酸盐氧化菌（NOB），导致亚硝态氮积累与氨氮去除率崩塌。\n"
            "   - 处置：增大内回流比或外回流比稀释进水氨氮浓度，避免高碱度原水直接冲击好氧前端。\n"
            "3. **污泥龄 (SRT) 与排泥过量**：硝化菌世代周期长（20 ℃ 约 2~3 天，10 ℃ 需 10 天以上），近期若集中大量压泥导致 MLSS 骤降，应立即停止排泥并投加同类型优质活性污泥接种。\n"
            "4. **厌氧段冲击或毒性抑制**：养殖场大规模消毒（过硫酸氢钾、戊二醛、烧碱等）进入污水站会毒害硝化菌；发现进水电导率/pH 突变时应切入应急事故池分批均质缓慢进水。\n"
            "5. **多级 A/O 负荷分配**：核对一级好氧与二级好氧各自氨氮削减率，定位是前段碳化抢氧还是后段硝化容积不足。\n\n"
            "## 二、出水总氮 (TN) 超标处置与碳源投加核算\n\n"
            "1. **判断瓶颈（硝态氮高 vs 氨氮高）**：\n"
            "   - 若出水氨氮低（< 5 mg/L）但总氮高，说明**硝化彻底但缺氧反硝化不足**。\n"
            "2. **检查缺氧池环境**：缺氧池 DO 必须 < 0.5 mg/L、搅拌机运转正常（无死区沉淀）；若内回流液 DO 过高（> 4.5 mg/L），适当降低好氧池末端曝气量。\n"
            "3. **检查内回流比**：理论脱氮率上限 $\\eta = R / (1 + R)$；内回流比 200% 时理论最高脱氮 66.7%，300% 时达 75%，400% 时达 80%。若内回流泵故障停运，总氮会立刻飙升。\n"
            "4. **碳氮比 (C/N) 与外加碳源估算**：\n"
            "   - 反硝化要求进水 **BOD5 / TN ≥ 4 ~ 5**（或 COD / TN ≥ 6 ~ 8）；经高效厌氧消化后的养殖废水常出现「高氨氮、低碳源」倒挂。\n"
            "   - 理论每去除 **1 mg 硝态氮 (NO3-N)** 需消耗约 **4 ~ 5 mg COD**；常用外加碳源 COD 当量参考：\n"
            "     - **乙酸钠（固体，58%~60% 含量）**：1 kg 约折合 0.45~0.50 kg COD；\n"
            "     - **葡萄糖（工业级固体）**：1 kg 约折合 0.85~0.95 kg COD；\n"
            "     - **复合液体碳源（常见 20~30 万 COD 当量）**：按实际检测 COD 值换算投加。\n"
            "   - 建议优先采用「部分原水超越厌氧段直接补入缺氧池」的零药费补碳方案，其次再投加乙酸钠。\n\n"
            "## 三、出水 COD 超标处置\n\n"
            "1. **先做「滤纸过滤对比试验」**：分别测原出水 COD 与 0.45 μm 滤纸过滤后清液 COD：\n"
            "   - 若过滤后 COD 大幅下降（降幅 > 30%），根因在 **二沉池跑泥/悬浮物 SS 超标** → 重点调二沉池、回流比及 PAC/PAM 混凝沉淀；\n"
            "   - 若过滤后 COD 依然高，根因在 **溶解性有机物未降解或难降解腐殖质偏高** → 排查厌氧/好氧段停留时间、DO 及深度氧化单元。\n"
            "2. **排查前段固液分离与厌氧池**：检查固液分离机筛网是否破损导致大量猪粪/饲料纤维直排入生化池；监测厌氧池 VFA/碱度比值（正常应 < 0.3~0.4，> 0.5 提示酸化预警）。\n\n"
            "## 四、出水总磷 (TP) 超标处置\n\n"
            "- **生物除磷**：保障厌氧段释磷环境（DO < 0.2 mg/L、无过多硝态氮回流干扰），好氧段充分吸磷，并通过**规律排泥**将富磷污泥排出系统（不排泥等于磷只在系统内循环！）。\n"
            "- **化学辅助除磷（PAC / 聚合硫酸铁）**：当出水 TP 持续接近或超过限值时，在二沉池前配水井或混凝反应池投加 PAC，按每去除 1 mg/L 总磷约需投加有效 Al2O3 1.5~2.5 mg/L（折合 10% 液体 PAC 约 15~25 mg/L）阶梯调试。\n\n"
            "## 五、冬夏两季专项运行策略\n\n"
            "- **冬季低温（水温 < 12 ℃）**：提前 2~3 周减少排泥，将好氧池 MLSS 提高至 4,500~6,000 mg/L；控制好氧池 DO 在 2.5~3.5 mg/L（低温氧转移率高，避免过曝气吹脱热量）；注意管路与加药箱防冻。\n"
            "- **夏季高温与暴雨冲栏高峰**：重点监控调节池液位留足 30%~40% 调蓄空间；做好雨污分流巡查防止雨水灌入稀释并冲刷生化污泥；关注风机房通风散热防止电机高温跳停。\n"
        ),
    },
    {
        "id": "KB-005",
        "title": "养殖污水站核心机电设备与水电药耗台账基线手册",
        "summary": "涵盖罗茨鼓风机、潜污泵、固液分离机、叠螺/压滤机巡检规范，以及 PAC/PAM/纯碱药耗与吨水电耗异常归因基线。",
        "category": "设备手册",
        "source_type": "text",
        "source_meta": "设备运维与能耗台账基线（v2 完整版）",
        "site_ids": [],
        "mode": "tool",
        "content": (
            "# 养殖污水站核心机电设备与水电药耗台账基线手册\n\n"
            "## 一、核心机电设备运行与巡检基线\n\n"
            "### 1. 罗茨鼓风机（生化段最大耗电单元，常占全站电耗 50%~70%）\n"
            "- **频率控制**：建议运行在 **30 ~ 48 Hz**；低于 25 Hz 电机自带风扇散热不足易烧毁，超过 50 Hz 易过载跳闸。\n"
            "- **压力与电流联动**：出口压力突升且电流同步上升 → 排查曝气支管误关、止回阀卡阻或微孔曝气盘结垢；出口压力突降且电流下降 → 排查皮带松弛打滑或主风管破裂。\n"
            "- **润滑与保养**：轴承箱温度应 **< 75 ℃**（手摸不烫手或红外测温核验）；齿轮箱润滑油（ISO VG220 中负荷齿轮油）油位保持在油镜 1/2~2/3 处，每运行 **2,000 ~ 3,000 小时** 更换一次；进气消音器空气滤棉每 1~2 周清理一次。\n"
            "- **切换原则**：一用一备风机建议每 **7 ~ 15 天** 定时切换运行，避免备用机长期静置锈死。\n\n"
            "### 2. 潜污提升泵与硝化液内回流泵\n"
            "- **防干转保护**：必须与池体液位浮球/液位计联锁，低于最低保护液位（如 0.5~0.8 m）强制停泵。\n"
            "- **堵塞与缠绕判别**：电流持续高于额定值 15% 或出水流量骤减 → 停泵吊起检查叶轮是否被养殖场毛发、编织袋纤维、死猪毛或木屑缠绕。\n"
            "- **绝缘与密封**：定期检查油室进水报警与电缆护套破损。\n\n"
            "### 3. 固液分离机（螺旋挤压 / 斜筛式）\n"
            "- **运行目标**：拦截原水中 60%~80% 粗大粪渣与悬浮纤维，大幅降低后端厌氧与好氧池有机负荷；出渣含水率一般控制在 **65% ~ 75%**（手握成团、指缝微湿不滴水）。\n"
            "- **巡检要点**：每日冲洗筛网防糊网；每周检查螺旋绞龙叶片磨损间隙（间隙过大导致跑渣严重、调节池快速淤积）。\n\n"
            "### 4. 污泥脱水机（叠螺机 / 板框压滤机）\n"
            "- **药剂选型**：养殖生化剩余污泥通常选用 **阳离子型 PAM（离子度 40~60，分子量 1000~1200 万）**，溶解配比 **0.1% ~ 0.2%**（熟化搅拌 ≥ 45 分钟，严禁结块成“鱼眼”堵泵）。\n"
            "- **出泥指标**：叠螺机泥饼含水率常规 78% ~ 82%，板框压滤机常规 60% ~ 75%；若泥饼发稀且滤液浑浊，优先核对 PAM 投加量、絮凝反应时间及进泥浓度。\n\n"
            "## 二、水电药耗台账对标基线与异常归因\n\n"
            "| 考核指标 | 常规参考基线（养殖污水） | 异常预警阈值 | 异常波动优先排查方向 |\n"
            "| :--- | :--- | :--- | :--- |\n"
            "| 吨水综合电耗 | 1.5 ~ 4.5 kWh/m³（视进水 COD 浓度） | 单日/单周较月均值偏高 > 30% | ① 好氧池过曝气（DO > 5 mg/L）；② 进水量骤减但风机未降频；③ 提升泵频繁启停或电表表底抄录错误 |\n"
            "| PAC 聚合氯化铝 | 30 ~ 120 g/m³（以 10% 液体/固体计） | 连续 3 天吨水药耗突增 > 50% | ① 固液分离故障致进水 SS 飙升；② 二沉池跑泥加大应急投药；③ 计量泵冲程/频率未回调 |\n"
            "| PAM 聚丙烯酰胺 | 混凝助凝 1 ~ 3 g/m³；脱水 3 ~ 6 kg/吨干泥 | 药耗翻倍或絮团细碎不成型 | ① PAM 选型离子度不匹配；② 溶解搅拌时间不足/结块；③ 原水 pH 异常影响絮凝 |\n"
            "| 纯碱 / 液碱 | 视氨氮硝化碱度缺口按需投加 | 碱耗持续激增 | ① 硝化液内回流泵停运（未能回收反硝化碱度）；② 进水氨氮浓度显著升高 |\n\n"
            "## 三、台账表底差值校验规范\n\n"
            "- **累计电表 / 水表（meter 模式）**：周期真实消耗量严格按 `期末最新读数 - 期初读数` 计算，严禁将每日表底读数直接累加。\n"
            "- **药剂投加（direct 模式）**：按单次实际投加重量（kg）累加汇总，并与月末盘库余量核对。\n"
        ),
    },
    {
        "id": "KB-006",
        "title": "养殖污水处理基本原理、核心水质指标含义与主流工艺路线详解",
        "summary": "系统讲解物理/化学/生物处理基本原理、COD/BOD/氨氮/总氮/总磷/ORP 指标含义，以及黑膜厌氧、UASB、A/O、两级 A/O、A²/O、SBR、MBR 与氧化塘工艺对比。",
        "category": "工艺与量程",
        "source_type": "text",
        "source_meta": "污水处理基础原理与工艺选型手册（v3 内置）",
        "site_ids": [],
        "mode": "tool",
        "content": (
            "# 养殖污水处理基本原理、核心指标与主流工艺路线详解\n\n"
            "## 一、养殖污水处理三大基本原理\n\n"
            "### 1. 物理处理（预处理与固液分离）\n"
            "- **核心作用**：通过机械拦截、重力沉降或气浮去除原水中粗大猪粪/禽粪、饲料残渣、毛发与砂砾，保护后端水泵并削减 30%~60% 悬浮态 COD。\n"
            "- **典型单元**：粗细格栅、沉砂池、螺旋挤压/斜筛固液分离机、均质调节池、溶气气浮（DAF）、二沉池。\n\n"
            "### 2. 生物处理（核心降解单元）\n"
            "- **厌氧消化四阶段原理**：适用于高浓度养殖废水（进水 COD 3,000~15,000 mg/L），在无氧环境下将大分子有机物转化为沼气（CH4 + CO2），可削减 60%~85% COD 且无需曝气耗电：\n"
            "  1. 水解阶段：不溶性纤维、蛋白、脂肪分解为可溶性小分子；\n"
            "  2. 酸化（发酵）阶段：生成挥发性脂肪酸（VFA）、醇类与 H2；\n"
            "  3. 产乙酸阶段：长链脂肪酸转化为乙酸；\n"
            "  4. 产甲烷阶段：产甲烷菌将乙酸和 H2/CO2 转化为甲烷（对 pH 6.8~7.4 和温度最敏感）。\n"
            "- **好氧碳化原理**：异养好氧菌在充足溶解氧（DO 2~4 mg/L）下将可溶性有机物氧化为 CO2、H2O 与新增菌体。\n"
            "- **生物脱氮原理（硝化 + 反硝化）**：\n"
            "  - **好氧硝化（Aerobic Nitrification）**：自养硝化菌将氨氮（NH4+）依次氧化为亚硝态氮（NO2-）和硝态氮（NO3-）；需充足 DO（≥ 2.0 mg/L）、长泥龄与充足碱度（每氧化 1 mg NH3-N 耗碱 7.14 mg CaCO3）。\n"
            "  - **缺氧反硝化（Anoxic Denitrification）**：缺氧段（DO < 0.5 mg/L）反硝化菌以有机物为碳源，将回流液中的 NO3- 还原为氮气（N2）逸出水面，实现真正意义上的总氮去除，同时回收约 50% 碱度（3.57 mg CaCO3/mg N）。\n"
            "- **生物除磷原理**：聚磷菌（PAOs）在严格厌氧段释放磷并吸收易降解有机物，在好氧段过量吸收水中磷酸盐，最终通过**定期排出富磷剩余污泥**实现除磷。\n\n"
            "### 3. 化学与深度处理\n"
            "- **混凝沉淀（PAC + PAM）**：PAC 水解产生高价铝离子中和胶体负电荷形成微小矾花，PAM 高分子长链架桥将小矾花凝聚成大颗粒快速沉淀，同时铝盐与磷酸根生成磷酸铝沉淀实现化学除磷。\n"
            "- **高级氧化（芬顿 / 臭氧）**：针对生化末端残留的难降解腐殖质 COD 与色度，利用羟基自由基（·OH）断链脱色。\n"
            "- **末端消毒**：次氯酸钠（NaClO）或紫外线杀灭粪大肠菌群，满足农灌或直排卫生学指标。\n\n"
            "## 二、养殖污水主流工艺路线对比与 SCADA 监控重点\n\n"
            "| 工艺名称 | 典型组合流程 | 适用场景与优势 | 运行短板与风险 | SCADA 重点监控点位 |\n"
            "| :--- | :--- | :--- | :--- | :--- |\n"
            "| **厌氧 + 单级 A/O** | 固液分离 → 调节池 → 黑膜/UASB → 缺氧 → 好氧 → 二沉 | 投资适中、运维成熟，最常见的猪场/牛场达标或农灌工艺 | 高氨氮废水单级脱氮受内回流比限制（理论上限 ~75%~80%） | 调节池液位、好氧 DO/pH、内回流泵、出水 COD/氨氮 |\n"
            "| **厌氧 + 两级 A/O（A/O/A/O）** | 厌氧 → 一级缺氧 → 一级好氧 → 二级缺氧 → 二级好氧 → 二沉 | 专为**高氨氮养殖废水**强化脱氮设计，一级脱除大部分 COD 与氨氮，二级深度脱氮稳定达标 | 工艺段多、二级缺氧常缺碳源需精准补碳，风机能耗略高 | 一/二级好氧 DO 与末端 pH、缺氧 ORP、碳源投加泵 |\n"
            "| **A²/O（厌氧-缺氧-好氧）** | 厌氧池 → 缺氧池 → 好氧池 → 二沉池 | 同步脱氮除磷，适合对总磷与总氮均有严格要求的中低浓度废水 | 污泥回流易将硝态氮带入厌氧池干扰释磷，碳源竞争激烈 | 厌氧 ORP、缺氧 DO、好氧 DO/pH、排泥频率 |\n"
            "| **UASB / USR 高效厌氧反应器** | 底部布水 → 颗粒污泥床 → 三相分离器 | 容积负荷高、占地小、沼气产率高，适合大型规模化养殖场前段削减 COD | 对进水 SS、pH、温度敏感，易发生酸化跑泥 | 厌氧进水温度、pH、ORP、沼气流量与压力 |\n"
            "| **黑膜沼气池（覆膜厌氧塘）** | 防渗土池 + HDPE 黑膜全封闭厌氧发酵 | 造价低、停留时间长（15~45 天）、抗冲击负荷能力极强 | 占地面积大，冬季无保温时低温产气与 COD 去除率下降 | 池体液位、沼气气压、溢流口水质 |\n"
            "| **SBR / CASS 间歇活性污泥法** | 单池按「进水-曝气-沉淀-滗水-闲置」时序循环 | 无需二沉池与污泥回流泵，占地紧凑，抗水质波动好 | 自动化时序控制依赖液位/电动阀/滗水器可靠性 | 周期时序状态、曝气阶段 DO、滗水器液位 |\n"
            "| **MBR（膜生物反应器）** | 生化池 + 中空纤维/平板超滤膜组件 | 出水 SS 趋近于 0、细菌拦截率高、可高 MLSS（6,000~10,000 mg/L）运行，占地极小 | 膜投资与更换成本高，养殖废水毛发/油脂极易造成膜污堵，需定期药洗 | 跨膜压差 (TMP)、产水流量、膜池曝气量、清洗液位 |\n"
            "| **氧化塘 / 人工湿地（生态还田）** | 厌氧发酵 → 兼性塘/好氧塘 → 农田灌溉 | 运行电耗极低、适合周边配套大面积农田/林地的种养结合模式 | 占地极大、冬季净化能力弱、遇连阴雨需足够调蓄容积防溢流 | 贮液池液位、外排/灌溉流量、农灌水质 pH/COD |\n\n"
            "## 三、核心水质与工艺指标物理意义速查\n\n"
            "- **COD（化学需氧量）**：反映水中有机物总量（含易降解 + 难降解），是最核心的综合有机污染指标。\n"
            "- **BOD5（五日生化需氧量）**：反映微生物 5 天内能降解的有机物量；**B/C 比（BOD5/COD）> 0.3** 表示可生化性良好，**< 0.25** 说明难降解有机物占比高。\n"
            "- **NH3-N（氨氮）与 TN（总氮）**：总氮 = 有机氮 + 氨氮 + 亚硝态氮 + 硝态氮；出水氨氮低但总氮高说明缺氧反硝化不彻底。\n"
            "- **DO（溶解氧）**：好氧池维持 2~4 mg/L，缺氧池 < 0.5 mg/L，厌氧池 < 0.2 mg/L。\n"
            "- **ORP（氧化还原电位）**：快速反映池体氧化/还原环境：好氧池通常 +100 ~ +300 mV，缺氧池 -150 ~ -50 mV，厌氧产甲烷池 -420 ~ -250 mV。\n"
            "- **SV30 与 SVI**：SV30 为 1000 mL 混合液静置 30 分钟后污泥体积占比；`SVI = SV30(%) × 10 / MLSS(g/L)`，用于判断活性污泥沉降性能与是否发生膨胀。\n"
        ),
    },
    {
        "id": "KB-007",
        "title": "养殖污水高氨氮抑制（FAN/FNA）与 UASB-A/O 碳氮比失衡机理诊断手册",
        "summary": "基于 Anthonisen (1976) 游离氨/游离亚硝酸抑制方程、Chen et al. (2008) 厌氧抑制综述与 HJ 497-2009，提供高氨氮养殖废水脱氮崩溃、UASB 酸化与 C/N 失衡的定量判定阈值与处置对策。",
        "category": "故障排查",
        "source_type": "text",
        "source_meta": "文献整理：Anthonisen (1976) JWPCF / Chen et al. (2008) Bioresour. Technol. / HJ 497-2009",
        "site_ids": [],
        "mode": "tool",
        "content": (
            "# 养殖污水高氨氮抑制（FAN/FNA）与 UASB-A/O 碳氮比失衡机理诊断手册\n\n"
            "## 一、游离氨（FAN）定量计算与抑制阈值（Anthonisen et al., 1976）\n\n"
            "养殖废水尿素与有机氮水解产生高浓度总氨氮（TAN，常达 300~1500 mg/L）。真正穿透细胞膜毒害微生物的是非离子态**游离氨（FAN, NH3）**，其占比随 **pH 升高和温度升高呈指数级上升**：\n\n"
            "- **计算公式**：`FAN (mg/L) = TAN × 10^pH / (exp(6344 / (273 + T)) + 10^pH)`（T 为水温 ℃）。\n"
            "- **好氧硝化菌抑制阈值（Anthonisen, 1976）**：\n"
            "  - **NOB（亚硝酸盐氧化菌）开始受抑**：FAN `0.1 ~ 1.0 mg/L` → 导致亚硝态氮累积、耗氧异常。\n"
            "  - **AOB（氨氧化菌）开始受抑**：FAN `10 ~ 150 mg/L` → 氨氮氧化停滞，出水氨氮骤升。\n"
            "- **UASB 产甲烷菌抑制阈值（Chen et al., 2008）**：\n"
            "  - **未驯化污泥**：FAN `> 80 ~ 150 mg/L` 明显抑制产甲烷活性，导致 VFA 累积与产气骤降；驯化后耐受上限约 `300 ~ 500 mg/L`。\n"
            "- **现场应对**：当水温高且 pH > 8.0 伴随氨氮升高时，优先核查进水稀释/回流比，严防过量投碱抬高 pH 引发 FAN 爆发。\n\n"
            "## 二、UASB + A/O 碳氮比（C/N）失衡诊断（HJ 497-2009 工程实践）\n\n"
            "- **典型痛点**：前段 UASB 高效削减 80%~90% 有机物后，进入缺氧 A 池的易降解碳源（BOD5/TN）往往严重不足。\n"
            "- **判定标准**：进缺氧段 `COD / TN ≥ 3 ~ 5`（或 `BOD5 / TN ≥ 2.5`）；若 `< 3.0`，反硝化碳源不足。\n"
            "- **典型特征**：出水氨氮已达标（硝化正常），但**出水总氮（TN）与硝态氮居高不下**，且缺氧池 ORP 偏正（> +50 mV）。\n"
            "- **现场调控**：① 适当旁通少量初沉/调节池原水直接进缺氧池补充碳源；② 精准投加乙酸钠/葡萄糖外碳源；③ 检查内回流比是否过大导致携带过量 DO 进入缺氧池消耗碳源。\n\n"
            "## 三、UASB 厌氧酸化早期预警指标\n\n"
            "- **VFA / ALK（挥发性脂肪酸 / 碱度比）**：`< 0.3` 稳定运行；`0.3 ~ 0.4` 负荷偏高预警；`> 0.5` 酸化风险极大，须立即减负荷或停进水循环缓冲。\n"
            "- **温度与 ORP**：中温 UASB 宜稳定在 `30 ~ 38 ℃`（日波动 `< 2 ℃`），底部产甲烷区 `ORP < -330 mV`；若 ORP 持续升至 `-150 mV` 以上，提示产甲烷受抑或有氧化性物质侵入。\n"
        ),
    },
    {
        "id": "KB-008",
        "title": "在线仪表数据质量体检与 DO/ORP 特征拐点排查指南",
        "summary": "区分现场仪表/通讯故障与真实工艺异常的确定性判定规范，涵盖空管恒 0、采集冻结、2^n 寄存器异常值以及 DO/ORP 特征拐点诊断。",
        "category": "故障排查",
        "source_type": "text",
        "source_meta": "智慧水务数据质量治理与在线传感诊断规范（内置）",
        "site_ids": [],
        "mode": "tool",
        "content": (
            "# 在线仪表数据质量体检与 DO/ORP 特征拐点排查指南\n\n"
            "## 一、先辨“表坏了”还是“工艺出事了”（数据质量前置体检）\n\n"
            "工业现场超过一半的“曲线异常”源自仪表、接线或网关采集故障。诊断工艺前必须先核验以下 4 类数据质量签名：\n\n"
            "1. **全时段恒为 0（空管 / 未上电 / 断线）**：\n"
            "   - 若某站全部 `*_显示值` 模拟量长期恒为 `0`，而 PLC 内部设定值/计时器正常跳动，通常是**模拟量扩展模块掉电、仪表供电断开、或网关寄存器映射错位**。\n"
            "   - 电磁流量计瞬时为 `0` 且累计不增：需联动核查**上游提升泵运行状态与液位**——泵运行且液位下降但流量为 0 属于表计/满管故障；泵未运行则属于工艺停运/待机。\n"
            "2. **长时间完全水平冻结（采集卡死 / 通讯中断）**：\n"
            "   - 模拟量连续数小时至数天方差为 0（`min == max == avg` 且非 0），大概率是仪表死机、4-20mA 保持输出或网关缓存未刷新。\n"
            "3. **2 的整数次幂或满量程占位值（寄存器解析异常）**：\n"
            "   - 读数恰好等于 `1048576`（2²⁰）、`65535`、`32767`、`-32768` 等特征值，属于 PLC 字序/浮点字节序错误或通信异常占位值，**严禁用于水量/药耗核算**。\n"
            "4. **执行器与传感器逻辑背离**：\n"
            "   - 风机高频运行但好氧池 DO 长期恒定不升：检查曝气盘堵塞、风管漏气或 DO 探头膜帽污染/未校准。\n\n"
            "## 二、DO 与 ORP 在线特征拐点（工艺微环境诊断）\n\n"
            "- **好氧池 DO 特征**：恒定风机频率下 DO 突然持续跌落，说明微生物耗氧速率（OUR）骤增，通常对应**进水高浓度有机/氨氮冲击负荷**；若 DO 持续爬升至 > 5 mg/L，说明进水负荷低或出现毒物抑制（微生物呼吸受阻），需核查是否过曝气浪费电耗或发生毒害。\n"
            "- **缺氧池 ORP 特征**：正常反硝化区间 `-150 ~ +50 mV`；反硝化完成时会出现明显下降拐点（Nitrate Knee）；若 ORP 长期偏正（> +50 mV），说明缺氧环境被破坏（内回流带氧过多或碳源耗尽）。\n"
            "- **好氧池 ORP 特征**：正常硝化区间 `+100 ~ +300 mV`；硝化完成会出现平台拐点；长期低于 `+50 mV` 提示曝气不足或高负荷冲击。\n"
        ),
    },
]


# ─────────────────────────────────────────────────────────────
# 纯 Python 文档解析工具（HTML/URL、DOCX、PDF、纯文本）
# ─────────────────────────────────────────────────────────────


class _HtmlToMarkdownParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self._skip_depth = 0
        self._in_title = False
        self.title = ""
        self._chunks: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t in {"script", "style", "noscript", "svg", "nav", "footer", "aside"}:
            self._skip_depth += 1
            return
        if t == "title":
            self._in_title = True
        if self._skip_depth > 0:
            return
        if t in {"h1", "h2", "h3", "h4"}:
            level = int(t[1])
            self._chunks.append(f"\n{'#' * level} ")
        elif t in {"p", "div", "section", "article", "br"}:
            self._chunks.append("\n")
        elif t == "li":
            self._chunks.append("\n- ")
        elif t == "tr":
            self._chunks.append("\n| ")
        elif t in {"td", "th"}:
            self._chunks.append(" ")

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in {"script", "style", "noscript", "svg", "nav", "footer", "aside"}:
            self._skip_depth = max(0, self._skip_depth - 1)
            return
        if t == "title":
            self._in_title = False
        if self._skip_depth > 0:
            return
        if t in {"td", "th"}:
            self._chunks.append(" |")
        elif t in {"h1", "h2", "h3", "h4", "p"}:
            self._chunks.append("\n")

    def handle_data(self, data: str) -> None:
        if self._in_title and not self.title:
            self.title = data.strip()
        if self._skip_depth > 0:
            return
        cleaned = re.sub(r"[ \t\r\n]+", " ", data)
        if cleaned.strip():
            self._chunks.append(cleaned)

    def get_markdown(self) -> str:
        raw = "".join(self._chunks)
        lines = [line.strip() for line in raw.splitlines()]
        out: list[str] = []
        blank = 0
        for line in lines:
            if not line:
                blank += 1
                if blank <= 1 and out:
                    out.append("")
            else:
                blank = 0
                out.append(line)
        return "\n".join(out).strip()


def _decode_bytes_text(raw: bytes) -> str:
    for enc in ("utf-8-sig", "utf-8", "gb18030", "latin-1"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="ignore")


def _extract_docx_text(raw: bytes) -> str:
    ns = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
    lines: list[str] = []
    with zipfile.ZipFile(io.BytesIO(raw)) as zf:
        if "word/document.xml" not in zf.namelist():
            return ""
        root = ET.fromstring(zf.read("word/document.xml"))
        body = root.find(f"{ns}body")
        if body is None:
            return ""
        for child in body:
            tag = child.tag
            if tag == f"{ns}p":
                texts = [t.text for t in child.iter(f"{ns}t") if t.text]
                line = "".join(texts).strip()
                if line:
                    lines.append(line)
            elif tag == f"{ns}tbl":
                rows: list[list[str]] = []
                for tr in child.findall(f"{ns}tr"):
                    cells: list[str] = []
                    for tc in tr.findall(f"{ns}tc"):
                        cell_txt = " ".join(
                            "".join(t.text for t in p.iter(f"{ns}t") if t.text).strip()
                            for p in tc.findall(f"{ns}p")
                        ).strip()
                        cells.append(cell_txt.replace("|", "/"))
                    if any(cells):
                        rows.append(cells)
                if rows:
                    col_n = max(len(r) for r in rows)
                    for r_idx, row in enumerate(rows):
                        padded = row + [""] * (col_n - len(row))
                        lines.append("| " + " | ".join(padded) + " |")
                        if r_idx == 0:
                            lines.append("| " + " | ".join(["---"] * col_n) + " |")
    return "\n".join(lines).strip()


def _decode_pdf_literal(token: bytes) -> str:
    if token.startswith(b"\xfe\xff"):
        return token[2:].decode("utf-16-be", errors="ignore")
    try:
        return token.decode("utf-8")
    except UnicodeDecodeError:
        return token.decode("gb18030", errors="ignore")


def _extract_pdf_text_pure_python(raw: bytes) -> str:
    """轻量纯 Python PDF 文本提取（支持未加密的标准 FlateDecode/明文文本 PDF）。"""
    segments: list[str] = []
    for match in re.finditer(rb"stream\r?\n(.*?)\r?\nendstream", raw, re.DOTALL):
        stream_data = match.group(1)
        candidates = [stream_data]
        try:
            candidates.insert(0, zlib.decompress(stream_data))
        except zlib.error:
            pass

        for data in candidates:
            if b"BT" not in data or b"Tj" not in data and b"TJ" not in data:
                continue
            page_parts: list[str] = []
            for lit in re.finditer(rb"\(((?:\\.|[^\\()])*)\)\s*Tj", data):
                unescaped = re.sub(rb"\\([()\\])", rb"\1", lit.group(1))
                txt = _decode_pdf_literal(unescaped).strip()
                if txt:
                    page_parts.append(txt)
            for arr in re.finditer(rb"\[(.*?)\]\s*TJ", data, re.DOTALL):
                inner_parts: list[str] = []
                for lit in re.finditer(rb"\(((?:\\.|[^\\()])*)\)", arr.group(1)):
                    unescaped = re.sub(rb"\\([()\\])", rb"\1", lit.group(1))
                    txt = _decode_pdf_literal(unescaped)
                    if txt:
                        inner_parts.append(txt)
                joined = "".join(inner_parts).strip()
                if joined:
                    page_parts.append(joined)
            if page_parts:
                segments.append("\n".join(page_parts))
                break

    if not segments:
        return ""
    out: list[str] = []
    for idx, seg in enumerate(segments, start=1):
        out.append(f"[Page {idx}]\n{seg}")
    return "\n\n".join(out).strip()


def parse_uploaded_file_base64(filename: str, content_base64: str) -> KbParsedPreviewOut:
    try:
        raw = base64.b64decode(content_base64, validate=False)
    except Exception as exc:  # noqa: BLE001
        return KbParsedPreviewOut(ok=False, error=f"文件解码失败：{exc}")
    if len(raw) > 12 * 1024 * 1024:
        return KbParsedPreviewOut(ok=False, error="单个文件大小不能超过 12MB")
    return parse_uploaded_file(filename, raw)


def parse_uploaded_file(filename: str, raw: bytes) -> KbParsedPreviewOut:
    clean_name = filename.strip() or "未命名文档"
    ext = clean_name.rsplit(".", 1)[-1].lower() if "." in clean_name else ""
    stem = clean_name.rsplit(".", 1)[0] if "." in clean_name else clean_name

    try:
        if ext in {"txt", "md", "markdown", "csv", "json"}:
            text = _decode_bytes_text(raw).strip()
            return KbParsedPreviewOut(
                ok=bool(text),
                title=stem,
                content=text[:180000],
                chars=len(text),
                source_meta=clean_name,
                error="" if text else "文件内容为空",
            )
        if ext in {"html", "htm"}:
            parser = _HtmlToMarkdownParser()
            parser.feed(_decode_bytes_text(raw))
            md = parser.get_markdown()
            return KbParsedPreviewOut(
                ok=bool(md),
                title=parser.title or stem,
                content=md[:180000],
                chars=len(md),
                source_meta=clean_name,
                error="" if md else "未从 HTML 中提取到有效正文",
            )
        if ext == "docx":
            md = _extract_docx_text(raw)
            return KbParsedPreviewOut(
                ok=bool(md),
                title=stem,
                content=md[:180000],
                chars=len(md),
                source_meta=clean_name,
                error="" if md else "未从 DOCX 中提取到文本内容",
            )
        if ext == "pdf":
            extracted = _extract_pdf_text_pure_python(raw)
            if len(extracted) < 30:
                return KbParsedPreviewOut(
                    ok=False,
                    title=stem,
                    content=extracted,
                    chars=len(extracted),
                    source_meta=clean_name,
                    warning="该 PDF 可能为扫描图片或自定义字体编码，纯文本提取内容较少；建议复制核心表格/条款后直接粘贴到下方正文框保存。",
                    error="PDF 可提取文本较少，请确认是否为扫描版 PDF 或手动补充正文",
                )
            return KbParsedPreviewOut(
                ok=True,
                title=stem,
                content=extracted[:180000],
                chars=len(extracted),
                source_meta=clean_name,
                warning="已提取 PDF 文本，保存前可快速校对表格与关键数值。",
            )
        return KbParsedPreviewOut(
            ok=False,
            title=stem,
            source_meta=clean_name,
            error=f"暂不支持 .{ext} 格式，请上传 PDF、DOCX、MD、TXT、CSV 或 HTML 文件",
        )
    except Exception as exc:  # noqa: BLE001
        return KbParsedPreviewOut(ok=False, title=stem, source_meta=clean_name, error=f"文件解析失败：{exc}")


async def fetch_url_to_markdown(url: str) -> KbParsedPreviewOut:
    clean_url = url.strip()
    parsed = urlparse(clean_url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return KbParsedPreviewOut(ok=False, error="仅支持合法的 http:// 或 https:// 网页链接")
    try:
        async with httpx.AsyncClient(timeout=20.0, follow_redirects=True) as client:
            resp = await client.get(
                clean_url,
                headers={"User-Agent": "HetuSCADA-KnowledgeBot/2.0"},
            )
        if resp.status_code >= 400:
            return KbParsedPreviewOut(
                ok=False,
                source_meta=clean_url,
                error=f"目标网页返回 HTTP {resp.status_code}",
            )
        ctype = (resp.headers.get("content-type") or "").lower()
        if "pdf" in ctype or clean_url.lower().endswith(".pdf"):
            return parse_uploaded_file(parsed.path.rsplit("/", 1)[-1] or "remote.pdf", resp.content)
        if "text/plain" in ctype or "text/markdown" in ctype:
            text = resp.text.strip()
            return KbParsedPreviewOut(
                ok=bool(text),
                title=parsed.path.rsplit("/", 1)[-1] or parsed.netloc,
                content=text[:180000],
                chars=len(text),
                source_meta=clean_url,
                error="" if text else "目标页面内容为空",
            )
        parser = _HtmlToMarkdownParser()
        parser.feed(resp.text)
        md = parser.get_markdown()
        if not md:
            return KbParsedPreviewOut(
                ok=False,
                source_meta=clean_url,
                error="未提取到有效正文（该页面可能依赖浏览器前端动态渲染，建议复制正文后以纯文本添加）",
            )
        return KbParsedPreviewOut(
            ok=True,
            title=parser.title or parsed.netloc,
            content=md[:180000],
            chars=len(md),
            source_meta=clean_url,
        )
    except Exception as exc:  # noqa: BLE001
        return KbParsedPreviewOut(ok=False, source_meta=clean_url, error=f"网页抓取失败：{exc}")


# ─────────────────────────────────────────────────────────────
# Redis CRUD 与行业初始化种子
# ─────────────────────────────────────────────────────────────


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _auto_summary(content: str) -> str:
    plain = re.sub(r"[#*|`>\-\n]+", " ", content)
    plain = re.sub(r"\s+", " ", plain).strip()
    return (plain[:86] + "…") if len(plain) > 86 else plain


async def ensure_kb_seeded(redis: Any) -> None:
    raw_ver = await redis.get(KB_SEEDED_REDIS_KEY)
    ver = raw_ver.decode("utf-8") if isinstance(raw_ver, bytes) else str(raw_ver or "")
    if ver == KB_SEED_VERSION:
        return
    now = _now_iso()
    for item in DEFAULT_INDUSTRY_DOCS:
        existing_raw = await redis.hget(KB_DOCS_REDIS_KEY, item["id"])
        # 仅在首次部署或从旧版内置基线升级（v1 -> v2）时写入，保留命中统计
        prev_hits = 0
        prev_agents: list[str] = []
        if existing_raw:
            try:
                text = existing_raw.decode("utf-8") if isinstance(existing_raw, bytes) else str(existing_raw)
                old_doc = KbDocRecord.model_validate_json(text)
                prev_hits = old_doc.hits
                prev_agents = old_doc.recent_agents
            except Exception:  # noqa: BLE001
                pass
        doc = KbDocRecord(
            id=item["id"],
            title=item["title"],
            summary=item["summary"],
            category=item["category"],
            source_type=item["source_type"],
            source_meta=item["source_meta"],
            site_ids=list(item["site_ids"]),
            mode=item["mode"],
            content=item["content"],
            chars=len(item["content"]),
            hits=prev_hits,
            recent_agents=prev_agents,
            enabled=True,
            updated_at=now,
        )
        await redis.hset(KB_DOCS_REDIS_KEY, doc.id, doc.model_dump_json())
    await redis.set(KB_SEEDED_REDIS_KEY, KB_SEED_VERSION)


async def seed_missing_industry_docs(redis: Any) -> int:
    """补齐缺失的养殖污水处理行业参考文档（不覆盖用户已修改的同名 ID 文档）。"""
    now = _now_iso()
    added = 0
    for item in DEFAULT_INDUSTRY_DOCS:
        exists = await redis.hexists(KB_DOCS_REDIS_KEY, item["id"])
        if exists:
            continue
        doc = KbDocRecord(
            id=item["id"],
            title=item["title"],
            summary=item["summary"],
            category=item["category"],
            source_type=item["source_type"],
            source_meta=item["source_meta"],
            site_ids=list(item["site_ids"]),
            mode=item["mode"],
            content=item["content"],
            chars=len(item["content"]),
            hits=0,
            recent_agents=[],
            enabled=True,
            updated_at=now,
        )
        await redis.hset(KB_DOCS_REDIS_KEY, doc.id, doc.model_dump_json())
        added += 1
    await redis.set(KB_SEEDED_REDIS_KEY, KB_SEED_VERSION)
    return added


async def _load_all_kb_docs(redis: Any) -> list[KbDocRecord]:
    await ensure_kb_seeded(redis)
    raw_map = await redis.hgetall(KB_DOCS_REDIS_KEY)
    docs: list[KbDocRecord] = []
    for raw in (raw_map or {}).values():
        try:
            text = raw.decode("utf-8") if isinstance(raw, bytes) else str(raw)
            docs.append(KbDocRecord.model_validate_json(text))
        except Exception:  # noqa: BLE001
            continue
    docs.sort(key=lambda d: (0 if d.mode == "pinned" else 1, d.id))
    return docs


async def list_kb_docs(
    redis: Any,
    *,
    site_id: int | None = None,
    category: str | None = None,
    keyword: str | None = None,
    enabled_only: bool = False,
) -> KbListOut:
    all_docs = await _load_all_kb_docs(redis)
    enabled_docs = [d for d in all_docs if d.enabled]
    pinned_docs = [d for d in enabled_docs if d.mode == "pinned"]

    filtered = all_docs
    if enabled_only:
        filtered = [d for d in filtered if d.enabled]
    if site_id is not None:
        filtered = [d for d in filtered if not d.site_ids or site_id in d.site_ids]
    if category and category != "全部":
        filtered = [d for d in filtered if d.category == category]
    if keyword and keyword.strip():
        kw = keyword.strip().lower()
        filtered = [
            d
            for d in filtered
            if kw in d.title.lower() or kw in d.summary.lower() or kw in d.content.lower()
        ]

    return KbListOut(
        total=len(all_docs),
        enabled_count=len(enabled_docs),
        pinned_count=len(pinned_docs),
        pinned_chars=sum(d.chars for d in pinned_docs),
        total_hits=sum(d.hits for d in all_docs),
        docs=filtered,
    )


async def get_kb_doc(redis: Any, doc_id: str) -> KbDocRecord | None:
    await ensure_kb_seeded(redis)
    raw = await redis.hget(KB_DOCS_REDIS_KEY, doc_id)
    if not raw:
        return None
    text = raw.decode("utf-8") if isinstance(raw, bytes) else str(raw)
    return KbDocRecord.model_validate_json(text)


async def create_kb_doc(redis: Any, payload: KbDocCreateIn) -> KbDocRecord:
    await ensure_kb_seeded(redis)
    doc_id = f"KB-{uuid.uuid4().hex[:6].upper()}"
    content = payload.content.strip()
    doc = KbDocRecord(
        id=doc_id,
        title=payload.title.strip(),
        summary=payload.summary.strip() or _auto_summary(content),
        category=payload.category.strip() or "工艺与量程",
        source_type=payload.source_type,
        source_meta=payload.source_meta.strip()
        or (payload.source_url.strip() if payload.source_type == "url" else "在线 Markdown 编辑"),
        source_url=payload.source_url.strip(),
        site_ids=sorted({int(x) for x in payload.site_ids if isinstance(x, int) and x > 0}),
        mode=payload.mode,
        content=content,
        chars=len(content),
        hits=0,
        recent_agents=[],
        enabled=payload.enabled,
        updated_at=_now_iso(),
    )
    await redis.hset(KB_DOCS_REDIS_KEY, doc.id, doc.model_dump_json())
    return doc


async def update_kb_doc(
    redis: Any,
    doc_id: str,
    payload: KbDocUpdateIn,
) -> KbDocRecord | None:
    doc = await get_kb_doc(redis, doc_id)
    if doc is None:
        return None
    if payload.title is not None:
        doc.title = payload.title.strip()
    if payload.summary is not None:
        doc.summary = payload.summary.strip()
    if payload.category is not None:
        doc.category = payload.category.strip() or doc.category
    if payload.site_ids is not None:
        doc.site_ids = sorted({int(x) for x in payload.site_ids if isinstance(x, int) and x > 0})
    if payload.mode is not None:
        doc.mode = payload.mode
    if payload.content is not None:
        doc.content = payload.content.strip()
        doc.chars = len(doc.content)
        if not doc.summary:
            doc.summary = _auto_summary(doc.content)
    if payload.enabled is not None:
        doc.enabled = payload.enabled
    doc.updated_at = _now_iso()
    await redis.hset(KB_DOCS_REDIS_KEY, doc.id, doc.model_dump_json())
    return doc


async def delete_kb_doc(redis: Any, doc_id: str) -> bool:
    await ensure_kb_seeded(redis)
    removed = await redis.hdel(KB_DOCS_REDIS_KEY, doc_id)
    return bool(removed)


async def resync_url_kb_doc(redis: Any, doc_id: str) -> tuple[KbDocRecord | None, str]:
    doc = await get_kb_doc(redis, doc_id)
    if doc is None:
        return None, "文档不存在"
    if doc.source_type != "url" or not doc.source_url:
        return None, "该文档不是网页链接来源，无法重新抓取"
    fetched = await fetch_url_to_markdown(doc.source_url)
    if not fetched.ok or not fetched.content:
        return None, fetched.error or "网页重新抓取失败"
    doc.content = fetched.content
    doc.chars = len(doc.content)
    doc.summary = _auto_summary(doc.content)
    doc.updated_at = _now_iso()
    await redis.hset(KB_DOCS_REDIS_KEY, doc.id, doc.model_dump_json())
    return doc, ""


# ─────────────────────────────────────────────────────────────
# 全应用 Agent 共享的知识库检索与工具执行引擎
# ─────────────────────────────────────────────────────────────


async def record_kb_hit(redis: Any, doc_id: str, scene_label: str) -> None:
    doc = await get_kb_doc(redis, doc_id)
    if doc is None:
        return
    doc.hits += 1
    if scene_label:
        recent = [x for x in doc.recent_agents if x != scene_label]
        recent.insert(0, scene_label)
        doc.recent_agents = recent[:5]
    await redis.hset(KB_DOCS_REDIS_KEY, doc.id, doc.model_dump_json())


def _tokenize_query(query: str) -> list[str]:
    parts = re.split(r"[\s,，。、;；/]+", query.strip().lower())
    return [p for p in parts if p]


async def search_kb_docs(
    redis: Any,
    query: str,
    *,
    site_id: int | None = None,
    limit: int = 5,
) -> list[KbSearchHitOut]:
    docs = await _load_all_kb_docs(redis)
    scoped = [
        d for d in docs if d.enabled and (not d.site_ids or site_id is None or site_id in d.site_ids)
    ]
    terms = _tokenize_query(query)
    if not terms:
        return []

    hits: list[KbSearchHitOut] = []
    for d in scoped:
        title_l = d.title.lower()
        summary_l = d.summary.lower()
        lines = d.content.splitlines()
        score = 0
        matched_line_idx = -1

        for term in terms:
            if term in title_l:
                score += 6
            if term in summary_l:
                score += 3
            for idx, line in enumerate(lines):
                if term in line.lower():
                    score += 2
                    if matched_line_idx < 0:
                        matched_line_idx = idx

        if score <= 0:
            continue

        if matched_line_idx >= 0:
            start = max(0, matched_line_idx - 2)
            end = min(len(lines), matched_line_idx + 6)
            snippet = "\n".join(lines[start:end]).strip()
        else:
            snippet = d.content[:420].strip()

        hits.append(
            KbSearchHitOut(
                doc_id=d.id,
                title=d.title,
                category=d.category,
                mode=d.mode,
                site_ids=d.site_ids,
                score=score,
                snippet=snippet[:600],
            )
        )

    hits.sort(key=lambda h: (-h.score, h.doc_id))
    return hits[:limit]


async def build_kb_system_block(
    redis: Any,
    *,
    site_id: int | None,
    scene_label: str,
) -> tuple[str, bool]:
    """构建供所有 Agent 共享的知识库上下文块（常驻必读全文 + 按需查阅目录）。

    Returns:
        (system_block_text, has_tool_docs)
    """
    docs = await _load_all_kb_docs(redis)
    scoped = [
        d for d in docs if d.enabled and (not d.site_ids or site_id is None or site_id in d.site_ids)
    ]
    if not scoped:
        return "", False

    pinned = [d for d in scoped if d.mode == "pinned"]
    tool_docs = [d for d in scoped if d.mode == "tool"]

    parts: list[str] = ["\n\n【企业运维知识库（养殖污水处理 · 请优先遵循知识库中的量程、标准与 SOP）】"]
    if pinned:
        parts.append("一、常驻必读文档（已全文载入，请直接引用）：")
        budget = 8000
        for d in pinned:
            excerpt = d.content[:budget]
            parts.append(f"\n--- [{d.id}] 《{d.title}》（{d.category}）---\n{excerpt}")
            await record_kb_hit(redis, d.id, scene_label)
            budget -= len(excerpt)
            if budget <= 200:
                break

    if tool_docs:
        parts.append(
            "\n二、可按需查阅知识库目录（如需查具体排放标准、排查 SOP 或设备手册，请调用 `kb_search` 或 `kb_read` 工具完整阅读，不要凭空猜测）："
        )
        for d in tool_docs[:40]:
            scope_txt = "全站通用" if not d.site_ids else f"站点 {d.site_ids}"
            parts.append(f"- [{d.id}] 《{d.title}》 | 分类：{d.category} | 适用：{scope_txt} | 摘要：{d.summary}")

    return "\n".join(parts), bool(tool_docs)


async def execute_kb_tool(
    redis: Any,
    *,
    tool_name: str,
    arguments: dict[str, Any],
    site_id: int | None,
    scene_label: str,
) -> str:
    if tool_name == "kb_search":
        query = str(arguments.get("query") or "").strip()
        if not query:
            return json.dumps({"error": "query 不能为空"}, ensure_ascii=False)
        hits = await search_kb_docs(redis, query, site_id=site_id, limit=5)
        for h in hits[:2]:
            await record_kb_hit(redis, h.doc_id, scene_label)
        return json.dumps(
            {
                "query": query,
                "hits": [h.model_dump() for h in hits],
            },
            ensure_ascii=False,
        )

    if tool_name == "kb_read":
        doc_id = str(arguments.get("doc_id") or "").strip()
        offset = int(arguments.get("offset") or 0)
        limit = min(6000, max(500, int(arguments.get("limit") or 4000)))
        doc = await get_kb_doc(redis, doc_id)
        if doc is None or not doc.enabled:
            return json.dumps({"error": f"未找到已启用的文档 {doc_id}"}, ensure_ascii=False)
        if doc.site_ids and site_id is not None and site_id not in doc.site_ids:
            return json.dumps({"error": f"文档 {doc_id} 不适用于当前站点"}, ensure_ascii=False)
        await record_kb_hit(redis, doc.id, scene_label)
        chunk = doc.content[max(0, offset) : max(0, offset) + limit]
        return json.dumps(
            {
                "doc_id": doc.id,
                "title": doc.title,
                "category": doc.category,
                "offset": max(0, offset),
                "total_chars": len(doc.content),
                "has_more": max(0, offset) + limit < len(doc.content),
                "content": chunk,
            },
            ensure_ascii=False,
        )

    return json.dumps({"error": f"未知工具：{tool_name}"}, ensure_ascii=False)


def get_kb_tool_schemas(api_mode: Literal["chat_completions", "responses"]) -> list[dict[str, Any]]:
    raw_specs = [
        {
            "name": "kb_search",
            "description": "在企业养殖污水处理知识库中按关键词检索相关文档（排放标准、池体量程、应急 SOP、设备手册），返回命中的文档 ID 与上下文片段。",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "检索关键词，可用空格分隔多个词，例如 'GB 18596 氨氮' 或 '溶解氧 骤降 排查'",
                    }
                },
                "required": ["query"],
            },
        },
        {
            "name": "kb_read",
            "description": "按文档 ID 完整读取知识库文档正文（保留完整 Markdown 表格与数值），支持分段偏移读取长文档。",
            "parameters": {
                "type": "object",
                "properties": {
                    "doc_id": {
                        "type": "string",
                        "description": "知识库文档 ID，例如 KB-002",
                    },
                    "offset": {
                        "type": "integer",
                        "description": "起始字符偏移量，默认 0",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "单次读取字符数（500~6000，默认 4000）",
                    },
                },
                "required": ["doc_id"],
            },
        },
    ]
    if api_mode == "responses":
        return [{"type": "function", **spec} for spec in raw_specs]
    return [{"type": "function", "function": spec} for spec in raw_specs]
