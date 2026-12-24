"""Local browser fixture, run with the backend dev environment."""

import time

import uvicorn
from test_engine import create_app, rig

engine, model, _ = rig.__wrapped__()
model.invalid = 1
complete = model.complete


def respond(name, node, data):
    time.sleep(0.3)
    if node == "remediate":
        model.plan = {
            **model.plan,
            "target_service": data["service"],
            "action_type": data["actions"][0],
        }
    return complete(name, node, data)


model.complete = respond
app = create_app(engine)


@app.post("/test/threshold")
def threshold():
    service = "inventory-service"
    metrics = engine.fleet.read(service)["metrics"]
    metrics["memory_mb"] = 50
    incident = engine.repo.create(
        "inventory-service:threshold:browser",
        service,
        [
            {
                "service_name": service,
                "alert_type": "threshold",
                "payload": {"metrics": metrics, "signals": ["memory_mb"]},
            }
        ],
    )
    engine.start(incident)
    return incident


uvicorn.run(app, host="127.0.0.1", port=18080, access_log=False)
