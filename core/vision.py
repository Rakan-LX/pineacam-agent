"""Connect the platform-owned AVC preview to an Agent camera."""

from native.video import avc_worker


def stream_with_agent(stop, publish, *, agent_camera, **options):
    """Run one live AVC preview with a JPEG source for authorized observation.

    The platform holds the camera lease throughout this call. The JPEG source
    follows the preview lifetime and can serve one active Station at a time.
    Closing that Station pauses observation and leaves the endpoint available
    for a replacement. The platform owns and closes the endpoint.
    """
    if "jpeg_callback" in options:
        raise ValueError("stream_with_agent owns the JPEG callback")
    if options.pop("prefetch", True) is not True:
        raise ValueError("stream_with_agent requires prefetch=True")
    with agent_camera.subscription() as receive:
        return avc_worker.stream(stop, publish, jpeg_callback=receive, prefetch=True, **options)
