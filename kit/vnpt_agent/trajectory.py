"""Atomic ATIF-v1.8 trajectory writer with gateway response_id tracking."""
from __future__ import annotations

import datetime as dt
import json
import pathlib
from typing import Any


class TrajectoryWriter:
    def __init__(self, logs_dir: pathlib.Path, agent_name: str, version: str, model_name: str) -> None:
        self.path = logs_dir / "trajectory.json"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.data: dict[str, Any] = {
            "schema_version": "ATIF-v1.8",
            "session_id": f"{logs_dir.parent.name}__{agent_name}",
            "agent": {
                "name": agent_name,
                "version": version,
                "model_name": model_name,
            },
            "steps": [],
            "final_metrics": {
                "total_prompt_tokens": 0,
                "total_completion_tokens": 0,
                "total_tokens": 0,
                "total_steps": 0,
            },
        }
        self._step_id = 0

    def next_step_id(self) -> int:
        return self._step_id + 1

    def add_step(
        self,
        *,
        source: str,
        message: str,
        model_name: str | None = None,
        response_id: str | None = None,
        tool_calls: list[dict[str, Any]] | None = None,
        observations: list[dict[str, Any]] | None = None,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        extra: dict[str, Any] | None = None,
    ) -> None:
        self._step_id += 1
        step: dict[str, Any] = {
            "step_id": self._step_id,
            "timestamp": dt.datetime.now(dt.timezone.utc).isoformat(),
            "source": source,
            "message": message,
        }
        if model_name:
            step["model_name"] = model_name
        if response_id:
            step["response_id"] = response_id
        if tool_calls:
            step["tool_calls"] = tool_calls
        if observations:
            step["observation"] = {"results": observations}
        if prompt_tokens or completion_tokens:
            step["metrics"] = {
                "prompt_tokens": int(prompt_tokens),
                "completion_tokens": int(completion_tokens),
                "total_tokens": int(prompt_tokens) + int(completion_tokens),
            }
            fm = self.data["final_metrics"]
            fm["total_prompt_tokens"] += int(prompt_tokens)
            fm["total_completion_tokens"] += int(completion_tokens)
            fm["total_tokens"] += int(prompt_tokens) + int(completion_tokens)
        if extra:
            step["extra"] = extra
        self.data["steps"].append(step)
        self.data["final_metrics"]["total_steps"] = self._step_id
        self.flush()

    def flush(self) -> None:
        import time

        payload = json.dumps(self.data, ensure_ascii=False, indent=2)
        tmp = self.path.with_suffix(".json.tmp")
        tmp.write_text(payload, encoding="utf-8")
        for attempt in range(5):
            try:
                tmp.replace(self.path)
                return
            except PermissionError:
                if attempt == 4:
                    self.path.write_text(payload, encoding="utf-8")
                    tmp.unlink(missing_ok=True)
                    return
                time.sleep(0.05 * (attempt + 1))
