"""``conductor service``: keep monitor workflows running in the background.

A per-user supervisor reads ``$CONDUCTOR_HOME/service.yaml`` and keeps one
background run of each enabled monitor alive, adopting runs it finds by the
ownership metadata it stamps on them and replacing them only after a stop is
confirmed. See ``docs/service.md``.

This package boundary imports nothing: the CLI sub-app is loaded on every
``conductor`` invocation, so platform managers, ``psutil`` and the CLI
integration adapter are imported only where they are used.
"""
