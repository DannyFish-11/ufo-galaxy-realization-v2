"""
Node 123: Calendar - 日历服务节点
==================================
提供日历管理、事件创建、提醒功能
"""
import os
import json
import uuid
from datetime import datetime, timedelta
from typing import Dict, Any, List, Optional
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from nodes.common.cors_config import get_cors_origins
from core import google_account
from core.atomic_json import atomic_write_json
from core.data_paths import data_path_or_legacy
from core.schedule import get_schedule

from nodes.common.node_auth import install_node_auth

app = FastAPI(title="Node 123 - Calendar", version="2.0.0")
app.add_middleware(CORSMiddleware, allow_origins=get_cors_origins(), allow_credentials=True, allow_methods=["*"], allow_headers=["*"])

# HTTP 面的身份认证。此前这个节点的 HTTP 面没有任何认证,且绑 0.0.0.0。
# 实现在 nodes.common.node_auth,判定复用 core.auth(网关与 launcher 早就在用)。
install_node_auth(app, "Node_123_Calendar")

# 配置
CALENDAR_FILE = os.getenv("CALENDAR_FILE") or data_path_or_legacy("calendar.json", "/tmp/calendar.json")

class Event(BaseModel):
    id: str
    title: str
    description: str = ""
    start_time: datetime
    end_time: datetime
    location: str = ""
    attendees: List[str] = []
    reminder_minutes: int = 15
    recurrence: Optional[str] = None  # daily, weekly, monthly
    color: str = "#3498db"
    created_at: datetime
    updated_at: datetime

class CreateEventRequest(BaseModel):
    title: str
    description: str = ""
    start_time: datetime
    end_time: datetime
    location: str = ""
    attendees: List[str] = []
    reminder_minutes: int = 15
    recurrence: Optional[str] = None
    color: str = "#3498db"

class CalendarManager:
    def __init__(self):
        self.events: Dict[str, Event] = {}
        self._load_events()

    def _load_events(self):
        """加载事件"""
        if os.path.exists(CALENDAR_FILE):
            try:
                with open(CALENDAR_FILE, 'r', encoding='utf-8') as f:
                    data = json.load(f)
                    for event_data in data.get("events", []):
                        event = Event(**event_data)
                        self.events[event.id] = event
            except Exception as e:
                print(f"Failed to load events: {e}")

    def _save_events(self):
        """保存事件"""
        try:
            atomic_write_json(CALENDAR_FILE, {'events': [e.dict() for e in self.events.values()]}, default=str)
        except Exception as e:
            print(f"Failed to save events: {e}")

    def create_event(self, **kwargs) -> Event:
        """创建事件"""
        now = datetime.now()
        event = Event(
            id=str(uuid.uuid4()),
            created_at=now,
            updated_at=now,
            **kwargs
        )
        self.events[event.id] = event
        self._save_events()
        self._remind(event)
        return event

    def update_event(self, event_id: str, **kwargs) -> Optional[Event]:
        """更新事件"""
        if event_id not in self.events:
            return None

        event = self.events[event_id]
        for key, value in kwargs.items():
            if hasattr(event, key):
                setattr(event, key, value)
        event.updated_at = datetime.now()
        self._save_events()
        self._remind(event)
        return event

    @staticmethod
    def _remind(event: Event) -> None:
        """提前 reminder_minutes 分钟提醒 —— 往到点的事里放一条(core/schedule.py),改日程就跟着改。"""
        start = event.start_time.astimezone().replace(tzinfo=None) if event.start_time.tzinfo else event.start_time
        at = start - timedelta(minutes=event.reminder_minutes)
        what = f"{start:%H:%M} 有「{event.title}」" + (f",在{event.location}" if event.location else "")
        every = {
            "daily": f"{at.minute} {at.hour} * * *",
            "weekly": f"{at.minute} {at.hour} * * {at.isoweekday() % 7}",
            "monthly": f"{at.minute} {at.hour} {at.day} * *",
        }.get(event.recurrence or "", "")
        get_schedule().cancel(f"event:{event.id}")
        if every or at > datetime.now():
            get_schedule().add(what, at=at, every=every, id=f"event:{event.id}")

    def delete_event(self, event_id: str) -> bool:
        """删除事件"""
        if event_id in self.events:
            del self.events[event_id]
            self._save_events()
            get_schedule().cancel(f"event:{event_id}")
            return True
        return False

    def get_event(self, event_id: str) -> Optional[Event]:
        """获取事件"""
        return self.events.get(event_id)

    def list_events(self, start: Optional[datetime] = None, 
                   end: Optional[datetime] = None) -> List[Event]:
        """列出事件"""
        events = list(self.events.values())

        if start:
            events = [e for e in events if e.end_time >= start]
        if end:
            events = [e for e in events if e.start_time <= end]

        return sorted(events, key=lambda x: x.start_time)

    def get_upcoming_events(self, days: int = 7) -> List[Event]:
        """获取即将发生的事件"""
        now = datetime.now()
        end = now + timedelta(days=days)
        return self.list_events(start=now, end=end)

    def get_events_for_day(self, date: datetime) -> List[Event]:
        """获取某天的事件"""
        start = date.replace(hour=0, minute=0, second=0)
        end = start + timedelta(days=1)
        return self.list_events(start=start, end=end)

    def check_conflicts(self, start: datetime, end: datetime, 
                       exclude_id: Optional[str] = None) -> List[Event]:
        """检查时间冲突"""
        conflicts = []
        for event in self.events.values():
            if exclude_id and event.id == exclude_id:
                continue
            # 检查是否有重叠
            if start < event.end_time and end > event.start_time:
                conflicts.append(event)
        return conflicts

# 全局日历管理器
calendar_manager = CalendarManager()

# ── 登录过 Google 之后:新日程写进 Google 主日历(手机上也看得见),查的时候两边一起看;
#    本机原有的日程留在本机,照旧能改能删。提醒一律由本机到点说(core/schedule.py)。

async def _google_events(start: Optional[datetime], end: Optional[datetime]) -> List[Event]:
    if not google_account.signed_in():
        return []
    return [Event(**e) for e in await google_account.list_events(start, end)]

async def _all_events(start: Optional[datetime], end: Optional[datetime]) -> List[Event]:
    both = calendar_manager.list_events(start=start, end=end) + await _google_events(start, end)
    return sorted(both, key=lambda e: e.start_time)

def _is_google(event_id: str) -> bool:
    return event_id not in calendar_manager.events and google_account.signed_in()

# ============ API 端点 ============

@app.get("/health")
async def health():
    return {
        "status": "healthy",
        "node_id": "123",
        "name": "Calendar",
        "events_count": len(calendar_manager.events),
        "timestamp": datetime.now().isoformat()
    }

@app.post("/events")
async def create_event(request: CreateEventRequest):
    """创建事件"""
    try:
        if not google_account.signed_in():
            return calendar_manager.create_event(**request.dict())
        event = Event(**await google_account.create_event(request.dict()))
        calendar_manager._remind(event.model_copy(update={"recurrence": request.recurrence}))
        return event
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/events")
async def list_events(start: Optional[datetime] = None, end: Optional[datetime] = None):
    """列出事件"""
    try:
        events = await _all_events(start, end)
        return {"events": events}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

# 注意:字面量路由 /events/upcoming 必须注册在参数路由 /events/{event_id} 之前 ——
# Starlette 按注册顺序匹配、无特异性排序,否则 /events/upcoming 会被 /events/{event_id}
# 以 event_id="upcoming" 抢先命中,upcoming 端点永远不可达。
@app.get("/events/upcoming")
async def get_upcoming_events(days: int = 7):
    """获取即将发生的事件"""
    try:
        now = datetime.now()
        events = await _all_events(now, now + timedelta(days=days))
        return {"events": events}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/events/{event_id}")
async def get_event(event_id: str):
    """获取事件详情"""
    if _is_google(event_id):
        return Event(**await google_account.get_event(event_id))
    event = calendar_manager.get_event(event_id)
    if not event:
        raise HTTPException(status_code=404, detail="Event not found")
    return event

@app.put("/events/{event_id}")
async def update_event(event_id: str, request: CreateEventRequest):
    """更新事件"""
    if _is_google(event_id):
        event = Event(**await google_account.update_event(event_id, request.dict()))
        calendar_manager._remind(event.model_copy(update={"recurrence": request.recurrence}))
        return event
    event = calendar_manager.update_event(event_id, **request.dict())
    if not event:
        raise HTTPException(status_code=404, detail="Event not found")
    return event

@app.delete("/events/{event_id}")
async def delete_event(event_id: str):
    """删除事件"""
    if _is_google(event_id):
        await google_account.delete_event(event_id)
        get_schedule().cancel(f"event:{event_id}")
        return {"success": True}
    success = calendar_manager.delete_event(event_id)
    if not success:
        raise HTTPException(status_code=404, detail="Event not found")
    return {"success": True}

@app.get("/conflicts")
async def check_conflicts(start: datetime, end: datetime, exclude_id: Optional[str] = None):
    """检查时间冲突"""
    try:
        conflicts = calendar_manager.check_conflicts(start, end, exclude_id)
        conflicts += [
            e for e in await _google_events(start, end)
            if e.id != exclude_id and start < e.end_time and end > e.start_time
        ]
        return {"conflicts": conflicts}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8123)
