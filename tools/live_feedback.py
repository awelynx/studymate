"""Part 2 panel: real Feather readings plus a teammate's relayed state file.

Run the JSON receiver separately. No camera or serial display bridge is started.
"""

import argparse
from pathlib import Path

from pydantic import SecretStr
import uvicorn

from studymate.agent import actions
from studymate.agent.device_find import local_config
from studymate.agent.http_service import create_app
from studymate.agent.service import load_service_settings
from studymate.agent.service_cli import StudyMateServer
from studymate.agent.service_types import ServiceSettings


def settings_for(state_path):
    devices = local_config()
    if not devices.get("main_url") or not devices.get("main_action_token"):
        raise ValueError("Missing private data/local/devices.toml")
    demo = load_service_settings("examples/demo-service.toml")
    groups = {name: group.model_copy(deep=True) for name, group in demo.action_map.items()}
    for group in groups.values():
        if group.gesture:
            group.gesture.hold_s = 1.0
        if group.display:
            group.display.hold_s = 15.0
    return ServiceSettings(
        config_profile="demo", environment_source="device",
        main_url=devices["main_url"], main_action_token=SecretStr(devices["main_action_token"]),
        camera_url=None, personal_source="file", perception_file=str(Path(state_path).resolve()),
        perception_managed=False, voice_enabled=False, chime_volume=0.02, voice_volume=0.02,
        action_map=groups, agent={"probes": {"count": 0}}, timezone="America/New_York",
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-path", default="data/local/perception-from-teammate.json")
    parser.add_argument("--db", default="data/local/hardware-panel.sqlite3")
    parser.add_argument("--port", type=int, default=8710)
    args = parser.parse_args()
    # Local bench/network setting only; the normal package default is unchanged.
    actions.TIMEOUT_SECONDS = 8.0
    app = create_app(args.db, settings=settings_for(args.state_path), force_fake=True,
                     mode="live", defer_perception_start=True)
    print("Real Feather environment + relayed perception state; waiting safely if no fresh state.", flush=True)
    print("Part 2 integration only: voice/chat/memory model integration is not under test.", flush=True)
    StudyMateServer(uvicorn.Config(app, host="127.0.0.1", port=args.port)).run()


if __name__ == "__main__":
    main()
