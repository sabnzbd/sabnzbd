# Writing tests

These rules apply to everyone. A test is done when it goes red: break the code it covers, see the test fail on the
right assert, and restore the code. Do this for every test that you add or change.

## What to test

- **Visible results**: the return value, the file on disk, the database record, the API output. Write the expected value
  out, so a mistake in the code is not repeated in the test.
- **One case per branch**: first look for a test to extend. A case earns its place if some bug only fails that case.
- **Every assert runs**: use `pytest.raises` for a refusal and `skipif` for a platform. An assert behind an `if`, inside a
  `try` that ignores errors, or in a loop over a list that can be empty, passes without checking anything.
- **Our code**: mock what is outside of SABnzbd (network, time, other programs) and keep the rest real. Give a mock
  different answers than the code would use by default, and check the arguments that it received.

## Speed

- Many combinations go in a loop inside one test, with the combination in the assert message. Every separate test costs a
  new configuration.
- Wait for a condition with `wait_for`. Replace `time.sleep` in the code with the `sleepless` fixture.
- Connect to `127.0.0.1`: `localhost` takes 2 seconds per connection on Windows.
- `test_functional_*` files start a real SABnzbd, shared by all tests in the file. Use them for what a unit test cannot
  reach, and `SABnzbdBaseTest` only if a browser is needed.

## Structure

- Shared fixtures are in `conftest.py`, other shared helpers in `testhelper.py`. The `config`, `platform` and `fake_fs`
  markers set up the configuration, operating system and filesystem.
- Write files to `tmp_path` and copy test data there first, so the repository stays unchanged.
- Keep fixtures and helpers that only one file uses in that file.
- Random values are repeatable: run again with the `TEST_SEED` that pytest shows at the start.
