"""Session sandbox: run every command and file operation of a session inside a Bubblewrap view.

``startup`` refuses an unusable isolation setup when the service starts. ``backend`` is the
sandboxed file and shell backend assembled per session; ``environment`` keeps the session's
private Python environment.
"""
