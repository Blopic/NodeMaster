from typing import Any


# Common Cloudflare PoPs. The city is kept in Chinese so the local UI can explain a
# CF-Ray code even when third-party IP quality queries are disabled.
EDGE_CITIES = {
    "AKL": ("NZ", "奥克兰"), "AKX": ("KZ", "阿克托别"),
    "AMS": ("NL", "阿姆斯特丹"), "ARN": ("SE", "斯德哥尔摩"), "ATH": ("GR", "雅典"),
    "ATL": ("US", "亚特兰大"), "AUH": ("AE", "阿布扎比"), "BCN": ("ES", "巴塞罗那"),
    "BEG": ("RS", "贝尔格莱德"), "BER": ("DE", "柏林"), "BKK": ("TH", "曼谷"),
    "BNE": ("AU", "布里斯班"), "BOG": ("CO", "波哥大"), "BOM": ("IN", "孟买"), "BOS": ("US", "波士顿"),
    "BRU": ("BE", "布鲁塞尔"), "BTS": ("SK", "布拉迪斯拉发"), "BUD": ("HU", "布达佩斯"),
    "BUF": ("US", "布法罗"), "CAI": ("EG", "开罗"), "CAN": ("CN", "广州"),
    "CCU": ("IN", "加尔各答"), "CDG": ("FR", "巴黎"), "CGK": ("ID", "雅加达"),
    "CHS": ("US", "查尔斯顿"), "CLT": ("US", "夏洛特"), "CMH": ("US", "哥伦布"),
    "CPH": ("DK", "哥本哈根"), "CTU": ("CN", "成都"), "CWB": ("BR", "库里蒂巴"),
    "DCA": ("US", "华盛顿"), "DEL": ("IN", "德里"), "DEN": ("US", "丹佛"),
    "DFW": ("US", "达拉斯"), "DME": ("RU", "莫斯科"), "DOH": ("QA", "多哈"),
    "DTW": ("US", "底特律"), "DUB": ("IE", "都柏林"), "DUS": ("DE", "杜塞尔多夫"), "DXB": ("AE", "迪拜"),
    "EWR": ("US", "纽瓦克"), "EZE": ("AR", "布宜诺斯艾利斯"), "FCO": ("IT", "罗马"),
    "FRA": ("DE", "法兰克福"), "FUK": ("JP", "福冈"), "GIG": ("BR", "里约热内卢"), "GLA": ("GB", "格拉斯哥"),
    "GRU": ("BR", "圣保罗"), "HAM": ("DE", "汉堡"), "HAN": ("VN", "河内"), "HEL": ("FI", "赫尔辛基"),
    "HKG": ("HK", "香港"), "HND": ("JP", "东京"), "IAD": ("US", "阿什本"),
    "IAH": ("US", "休斯敦"), "ICN": ("KR", "首尔"), "IND": ("US", "印第安纳波利斯"), "IST": ("TR", "伊斯坦布尔"),
    "JAX": ("US", "杰克逊维尔"), "JFK": ("US", "纽约"), "JNB": ("ZA", "约翰内斯堡"),
    "KHH": ("TW", "高雄"), "KIX": ("JP", "大阪"), "KUL": ("MY", "吉隆坡"),
    "LAS": ("US", "拉斯维加斯"), "LAX": ("US", "洛杉矶"), "LHR": ("GB", "伦敦"),
    "LIM": ("PE", "利马"), "LIS": ("PT", "里斯本"), "LYS": ("FR", "里昂"),
    "MAA": ("IN", "金奈"), "MAD": ("ES", "马德里"), "MAN": ("GB", "曼彻斯特"),
    "MCI": ("US", "堪萨斯城"), "MCO": ("US", "奥兰多"), "MEL": ("AU", "墨尔本"),
    "MEX": ("MX", "墨西哥城"), "MFM": ("MO", "澳门"), "MIA": ("US", "迈阿密"),
    "MNL": ("PH", "马尼拉"), "MRS": ("FR", "马赛"), "MSP": ("US", "明尼阿波利斯"),
    "MUC": ("DE", "慕尼黑"), "MXP": ("IT", "米兰"), "NBO": ("KE", "内罗毕"),
    "NRT": ("JP", "东京"), "OAK": ("US", "奥克兰"), "ORD": ("US", "芝加哥"),
    "OSL": ("NO", "奥斯陆"), "OTP": ("RO", "布加勒斯特"),
    "PDX": ("US", "波特兰"), "PEK": ("CN", "北京"), "PER": ("AU", "珀斯"),
    "PHL": ("US", "费城"), "PHX": ("US", "凤凰城"), "PIT": ("US", "匹兹堡"),
    "PRG": ("CZ", "布拉格"), "PTY": ("PA", "巴拿马城"), "QRO": ("MX", "克雷塔罗"),
    "RDU": ("US", "罗利"), "RIC": ("US", "里士满"), "RIO": ("BR", "里约热内卢"),
    "RUH": ("SA", "利雅得"), "SAN": ("US", "圣迭戈"), "SAT": ("US", "圣安东尼奥"), "SCL": ("CL", "圣地亚哥"),
    "SEA": ("US", "西雅图"), "SFO": ("US", "旧金山"), "SGN": ("VN", "胡志明市"),
    "SIN": ("SG", "新加坡"), "SJC": ("US", "圣何塞"),
    "SLC": ("US", "盐湖城"), "SMF": ("US", "萨克拉门托"),
    "SNA": ("US", "橙县"), "SOF": ("BG", "索非亚"), "STL": ("US", "圣路易斯"),
    "STR": ("DE", "斯图加特"), "SVO": ("RU", "莫斯科"), "SYD": ("AU", "悉尼"),
    "TLL": ("EE", "塔林"), "TLV": ("IL", "特拉维夫"), "TPE": ("TW", "台北"), "TSN": ("CN", "天津"),
    "VIE": ("AT", "维也纳"), "VNO": ("LT", "维尔纽斯"), "WAW": ("PL", "华沙"),
    "WLG": ("NZ", "惠灵顿"), "WUH": ("CN", "武汉"), "YUL": ("CA", "蒙特利尔"),
    "YVR": ("CA", "温哥华"), "YYC": ("CA", "卡尔加里"), "YYZ": ("CA", "多伦多"),
    "ZAG": ("HR", "萨格勒布"), "ZRH": ("CH", "苏黎世"),
}

COUNTRY_NAMES = {
    "AE": "阿联酋", "AR": "阿根廷", "AT": "奥地利", "AU": "澳大利亚", "BE": "比利时",
    "BG": "保加利亚", "BR": "巴西", "CA": "加拿大", "CH": "瑞士", "CL": "智利", "CN": "中国", "CO": "哥伦比亚",
    "CZ": "捷克", "DE": "德国", "DK": "丹麦", "EE": "爱沙尼亚", "EG": "埃及", "ES": "西班牙",
    "FI": "芬兰", "FR": "法国", "GB": "英国", "GR": "希腊", "HK": "中国香港",
    "HU": "匈牙利", "ID": "印度尼西亚", "IE": "爱尔兰", "IL": "以色列", "IN": "印度",
    "IT": "意大利", "JP": "日本", "KE": "肯尼亚", "KR": "韩国", "KZ": "哈萨克斯坦", "LT": "立陶宛",
    "MO": "中国澳门", "MX": "墨西哥", "MY": "马来西亚", "NL": "荷兰", "NO": "挪威",
    "NZ": "新西兰", "PA": "巴拿马", "PE": "秘鲁", "PH": "菲律宾", "PL": "波兰",
    "PT": "葡萄牙", "QA": "卡塔尔", "RO": "罗马尼亚", "RU": "俄罗斯", "SA": "沙特阿拉伯",
    "RS": "塞尔维亚", "SE": "瑞典", "SG": "新加坡", "SK": "斯洛伐克", "TH": "泰国", "TR": "土耳其",
    "TW": "中国台湾", "US": "美国", "VN": "越南", "ZA": "南非",
}

IP_TYPE_LABELS = {"residential": "家宽", "business": "商宽", "education": "教育网", "hosting": "数据中心 / CDN",
                  "mobile": "移动网络", "isp": "运营商网络", "government": "政府网络", "unknown": "未知"}
IP_TYPES = tuple(IP_TYPE_LABELS)
TYPE_ALIASES = {
    "residential": "residential", "residential isp": "residential", "fixed line isp": "residential",
    "business": "business", "commercial": "business", "company": "business", "corporate": "business",
    "education": "education", "university": "education", "university/college/school": "education",
    "hosting": "hosting", "datacenter": "hosting", "data center": "hosting", "cdn": "hosting",
    "data center/web hosting/transit": "hosting", "mobile": "mobile", "mobile isp": "mobile",
    "isp": "isp", "government": "government", "military": "government",
}


def ip_type_evidence(data: dict[str, Any]) -> str | None:
    if data.get("datacenter") is True or data.get("hosting") is True:
        return "hosting"
    if data.get("mobile") is True:
        return "mobile"
    value = data.get("network_type")
    return TYPE_ALIASES.get(value.strip().casefold()) if isinstance(value, str) else None


def classify_ip(rows: list[dict[str, Any]]) -> str | None:
    types = {kind for row in rows if row["status"] == "passed" and (kind := ip_type_evidence(row["data"]))}
    specific = types - {"isp"}
    if len(specific) == 1:
        return next(iter(specific))
    return "isp" if not specific and "isp" in types else None
