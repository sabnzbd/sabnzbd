# Needed for correct test-detection
import pytest

# Show the values if an assert in the helper functions fails
pytest.register_assert_rewrite("tests.testhelper")
