"""Teams and Email notifications for incidents and approvals.

The System Map's "Who to tell" boxes (Microsoft Teams, Email) are told about the events of their
environment by a poller (app.notifications.poller), which Celery beat starts every 15 seconds
(app.tasks.notifications). It reads the incident timeline, so no workflow has to change.
"""
