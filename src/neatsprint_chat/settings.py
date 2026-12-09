from __future__ import annotations

from neatsprint_lib.settings import ServiceSettings


class Settings(ServiceSettings):
    service_name: str = "chat"
    api_prefix: str = "chat"

    bootstrap_token: str | None = None
    service_token: str | None = None
    team_internal_url: str = "http://neatsprint-team:8000"

    # Messaging (P2-T03).
    chat_rate_limit_per_minute: int = 30
    chat_edit_window_minutes: int = 15
    chat_history_limit: int = 50
    chat_message_max_length: int = 8000

    # WebSocket gateway (P2-T04).
    chat_ticket_ttl_seconds: int = 60
    chat_presence_ttl_seconds: int = 120
    chat_ws_ping_seconds: int = 30
    chat_ws_max_minutes: int = 30
    chat_max_connections_per_user: int = 8

    # Daily scrum reminder (P2-T06). Times are stored and compared in UTC.
    standup_scheduler_enabled: bool = True
    standup_check_seconds: int = 60


settings = Settings()
