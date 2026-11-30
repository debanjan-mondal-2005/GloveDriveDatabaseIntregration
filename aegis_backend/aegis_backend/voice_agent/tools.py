"""Callable rover tools shared across drive, sequences, status, and confirmed settings."""

from .client import RoverVoiceClient


def drive(dir_code: str, seconds: float | None = None, *, client: RoverVoiceClient) -> dict:
    """Validate and execute a bounded directional drive through the backend safety validator."""
    return client.drive(dir_code, seconds)


def drive_sequence(steps: list[dict], *, client: RoverVoiceClient) -> dict:
    """Validate and start a sequential multi-step movement routine in one go."""
    return client.drive_sequence(steps)


def stop_car(*, client: RoverVoiceClient) -> dict:
    """Immediately stop all rover drive motors (and abort any active drive sequence)."""
    return client.stop()


def get_status(topic: str = "all", *, client: RoverVoiceClient) -> dict:
    """Fetch fresh rover sensor/actuator readings including obstacle distance (5s staleness enforced)."""
    return client.get_status(topic=topic)


def propose_settings(
    *,
    speed: float | None = None,
    speed_a: float | None = None,
    speed_b: float | None = None,
    servo_angle: float | None = None,
    servo_mode: str | None = None,
    stop_cm: float | None = None,
    client: RoverVoiceClient,
) -> dict:
    """Validate proposed speed/servo/ultrasonic settings without applying until user confirms."""
    return client.propose_settings(
        speed=speed,
        speed_a=speed_a,
        speed_b=speed_b,
        servo_angle=servo_angle,
        servo_mode=servo_mode,
        stop_cm=stop_cm,
    )


def apply_settings(payload: dict, *, client: RoverVoiceClient) -> dict:
    """Apply previously user-confirmed settings to the rover."""
    return client.apply_settings(payload)


def query_database(sql: str, *, client: RoverVoiceClient) -> dict:
    """Execute a validated read-only SQL SELECT query against the rover telemetry/alert/session DB."""
    return client.query_database(sql)
