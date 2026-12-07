"""Provider adapter dependencies for the application."""

from app.providers.mock import MockProvider


_mock_provider = MockProvider()


def get_payment_provider() -> MockProvider:
    """Return the process-wide provider adapter."""
    # A RazorpayProvider can replace this adapter when the integration is ready.
    return _mock_provider


__all__ = ["MockProvider", "get_payment_provider"]
