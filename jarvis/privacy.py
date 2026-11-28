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
    web_access_approved: bool = False
    memory_access_approved: bool = False
    memory_shared_for_cloud: bool = False

    def validate(self) -> None:
        if self.provider == "online" and not self.prompt_approved_for_cloud:
            raise PrivacyError("Online inference requires approval to send this mission prompt to the configured provider.")
        if self.provider == "local" and (self.files_approved_for_cloud or self.desktop_approved_for_cloud):
            raise PrivacyError("Cloud data sharing flags only apply to online inference.")
        if self.provider == "local" and self.memory_shared_for_cloud:
            raise PrivacyError("Cloud memory sharing only applies to online inference.")
        if self.memory_shared_for_cloud and not self.memory_access_approved:
            raise PrivacyError("Sharing memory with a provider also requires enabling memory access for this run.")
        if self.provider == "online" and self.memory_access_approved and not self.memory_shared_for_cloud:
            raise PrivacyError("Online missions need the separate memory-sharing grant before they can read saved memory.")

    def permits_tool(self, sensitivity: str) -> bool:
        if sensitivity == "public":
            return True
        if sensitivity == "network_read":
            return self.web_access_approved
        if sensitivity == "user_memory":
            if not self.memory_access_approved:
                return False
            return self.provider == "local" or (
                self.provider == "online" and self.prompt_approved_for_cloud and self.memory_shared_for_cloud
            )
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
            parts = ["local inference; model prompts stay on this PC"]
        else:
            parts = ["mission prompt sent through an online provider profile"]
        if self.web_access_approved:
            parts.append("public web queries and requested HTTPS URLs are sent to their public hosts; web tools do not send local files or desktop state")
        else:
            parts.append("web access is disabled for this mission")
        if self.files_approved_for_cloud:
            parts.append("local file results may be sent to the provider")
        if self.desktop_approved_for_cloud:
            parts.append("desktop UI details and screenshots may be sent to the provider")
        if self.memory_shared_for_cloud:
            parts.append("selected saved memories may be sent to the online provider")
        elif self.memory_access_approved:
            parts.append("saved memory is available to this local mission")
        else:
            parts.append("cross-mission memory is disabled for this run")
        return "; ".join(parts)
