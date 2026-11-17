# filter_utils.py

# 你的規則字典，之後若學校 API 格式有變，只改這裡就好
PERIOD_MAP = {
    "morning": {"1", "2", "3", "4"},
    "afternoon": {"5", "6", "7", "8", "9", "10"},
    "evening": {"A", "B", "C"},
    "none": set()
}

def get_target_periods(period_group: str, explicit_periods: list) -> set:
    """整合優先級：若有 explicit_periods 則優先使用，否則才用分類對照"""
    if explicit_periods:
        return set(explicit_periods)
    return PERIOD_MAP.get(period_group, set())

# 修改 is_course_match 函式，確保能比對正確
def is_course_match(course_time_str: str, target_day: str, target_periods: set) -> bool:
    """
    course_time_str: "W10,W9"
    target_day: "W"
    target_periods: {"9", "10"}
    """
    if not target_day: return True
    
    # 強韌的分割與清理
    slots = [s.strip() for s in course_time_str.split(',') if s.strip()]
    
    for slot in slots:
        # slot 範例: "W10"
        # 為了安全，我們取出第一個字元當作 day，剩下的全當作 period
        day = slot[0]
        period = slot[1:] # 直接取剩餘字串，無論是 1 位數(W9)還是 2 位數(W10)都能正確抓到
        
        if day == target_day:
            # target_periods 是 AI 解析出來的數字集合
            # 我們直接比對字串，這樣 "9" == "9", "10" == "10"
            if not target_periods or period in target_periods:
                return True
    return False

