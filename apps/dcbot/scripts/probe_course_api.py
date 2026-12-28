import aiohttp
import asyncio
import json
from config import COURSE_API_URL, COURSE_SEMESTER

# 保持與原來的邏輯一致
def build_course_payload(course_no="", course_name="", course_teacher=""):
    return {
        "Semester": COURSE_SEMESTER,
        "CourseNo": course_no,
        "CourseName": course_name,
        "CourseTeacher": course_teacher,
        "Dimension": "",
        "CourseNotes": "",
        "ForeignLanguage": 0,
        "OnlyGeneral": 0,
        "OnleyNTUST": 0,
        "OnlyMaster": 0,
        "OnlyUnderGraduate": 0,
        "Language": "zh",
        "CampusNotes": "undefined"
    }

async def test_empty_search():
    payload = build_course_payload()
    
    print(f"正在測試無參數 Payload: {json.dumps(payload, ensure_ascii=False)}")
    print(f"目標 API 網址: {COURSE_API_URL}")
    
    # 建立 aiohttp 的 ClientSession
    # ssl=False 對應原先的 verify=False
    async with aiohttp.ClientSession() as session:
        try:
            async with session.post(
                COURSE_API_URL, 
                json=payload, 
                ssl=False, 
                timeout=aiohttp.ClientTimeout(total=30)
            ) as response:
                
                if response.status == 200:
                    data = await response.json()
                    print(f"✅ 連線成功！API 回傳筆數: {len(data)}")
                    if len(data) > 0:
                        print("第一筆資料範例:", json.dumps(data[0], ensure_ascii=False, indent=2))
                    else:
                        print("⚠️ API 回傳空清單 [] (可能是該學期該條件下無課程)")
                else:
                    text = await response.text()
                    print(f"❌ API 回傳狀態碼: {response.status}")
                    print("回應內容:", text)
                    
        except Exception as e:
            print(f"❌ 測試發生錯誤: {e}")

if __name__ == "__main__":
    # 執行非同步主函式
    asyncio.run(test_empty_search())