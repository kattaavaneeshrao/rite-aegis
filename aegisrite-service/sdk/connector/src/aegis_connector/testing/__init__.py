"""Helpers for testing connectors: a reference connector and the conformance suite."""

from aegis_connector.testing.conformance import ConformanceSuite
from aegis_connector.testing.fakes import StaticLogConnector

__all__ = ["ConformanceSuite", "StaticLogConnector"]
