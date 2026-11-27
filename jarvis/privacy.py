from __future__ import annotations

from dataclasses import dataclass


class PrivacyError(PermissionError):
    pass


@dataclass(frozen=True)
class MissionPrivacy:
    provider: str
    prompt_approved_for_cloud: bool = False
    files_approved_for_cloud: bool = False
    desktop_approved_for_cloud: bool = False

    def validate(self) -> None:
        if self.provider == "online" and not self.prompt_approved_for_cloud:
            raise PrivacyError("Online inference requires approval to send this mission prompt to the configured provider.")
        if self.provider == "local" and (self.files_approved_for_cloud or self.desktop_approved_for_cloud):
            raise PrivacyError("Cloud data sharing flags only apply to online inference.")

    def permits_tool(self, sensitivity: str) -> bool:
        if sensitivity == "public":
            return True
        if sensitivity == "mission_state":
            return self.provider == "local" or (self.provider == "online" and self.prompt_approved_for_cloud)
        if self.provider == "local":
            return sensitivity in {"local_file", "desktop_state", "desktop_action", "local_execution"}
        if sensitivity == "local_file":
            return self.files_approved_for_cloud
        if sensitivity in {"desktop_state", "desktop_action"}:
            return self.desktop_approved_for_cloud
        if sensitivity == "local_execution":
            return self.provider == "local"
        return False

    def privacy_label(self) -> str:
        if self.provider == "local":
            return "local inference; mission data stays on this PC"
        parts = ["mission prompt sent through an online provider profile"]
        if self.files_approved_for_cloud:
            parts.append("local file results may be sent to the provider")
        if self.desktop_approved_for_cloud:
            parts.append("desktop UI details and screenshots may be sent to the provider")
        return "; ".join(parts)
