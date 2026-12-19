# Browser setup

Sets up chrome-browser on macOS and Windows: `playwright-cli`, Google Chrome, the Playwright extension and its token. Below, `setup` means `python3 <this-dir>/setup.py` and `pwb` means `python3 <this-dir>/pwb.py`, where `<this-dir>` is the absolute directory you read this file from. On Windows, use `python` wherever `python3` is not found.

**Never read, print, copy or type the extension token yourself.** The user pastes it; you only check that it is there.

1. **Check.** Run `setup check`. It prints `ok` or `MISSING` for each of the four parts. If all are `ok`, go to step 5.

2. **Tools.** If `playwright-cli` is `MISSING`, run `npm install -g @playwright/cli@latest`. Then run `setup check` again; if it is still `MISSING` and the check says it is installed but not on PATH (common with pixi's Node), run the link command it prints. This needs Node.js and npm. On Windows without admin rights, download the Windows x64 `.zip` from https://nodejs.org, extract it to `%LOCALAPPDATA%\Programs\nodejs`, add that folder and `%APPDATA%\npm` to the user `PATH` (Settings > Edit environment variables for your account), and open a new terminal before installing. If `Google Chrome` is `MISSING`, ask the user to install it from https://www.google.com/chrome and to confirm when done; stop if they do not.

3. **Extension.** If `Playwright extension` is `MISSING`:
   1. Run `setup extension`. It opens the extension's Chrome Web Store page in Chrome.
   2. Tell the user to click **Add to Chrome**, then **Add extension**.
   3. Ask the user, with your ask-user tool, to confirm it is installed. Wait for the answer.
   4. Run `setup check` again. If the extension is still `MISSING`, ask once more, then stop and say what is missing.

4. **Token.** If `extension token` is `MISSING`, follow the steps for the user's platform.

   On macOS:
   1. Run `setup token`. It opens the extension's manage page in Chrome, adds an `export PLAYWRIGHT_MCP_EXTENSION_TOKEN=` line at the end of `~/.zshenv`, and opens that file in the default text editor.
   2. Tell the user: on the manage page, click the copy button next to the token, paste it right after the `=` on the last line of `~/.zshenv`, and save. Pasting the whole copied `PLAYWRIGHT_MCP_EXTENSION_TOKEN=...` is fine; the next check fixes the doubled name.
   3. Ask the user, with your ask-user tool, to confirm it is saved. Wait for the answer.
   4. Run `setup check` again. If it says the token line in `~/.zshenv` is empty, the paste did not land: ask the user to paste and save again.

   On Windows there is no `~/.zshenv`; the token lives in a User environment variable:
   1. Run `setup token`. It opens the extension's manage page in Chrome and prints what to do next.
   2. Tell the user: on the manage page, click the copy button next to the token, then in a new PowerShell window run `setx PLAYWRIGHT_MCP_EXTENSION_TOKEN <value>` themselves, pasting only the part after the `=`. Setting it under **Edit environment variables for your account** works too. Never run `setx` with the token yourself.
   3. Ask the user, with your ask-user tool, to confirm it is saved. Wait for the answer.
   4. Run `setup check` again. It reads both this session's environment and the saved User variable.

5. **Verify.** On macOS run `zsh -c 'source ~/.zshenv; python3 <this-dir>/pwb.py attach'`; on Windows run, in one PowerShell command, `$env:PLAYWRIGHT_MCP_EXTENSION_TOKEN = [Environment]::GetEnvironmentVariable('PLAYWRIGHT_MCP_EXTENSION_TOKEN', 'User'); python <this-dir>\pwb.py attach` so it sees the saved User variable without printing it. Then run `pwb done`.
   - If attach says the token is unset, the token was not saved where the shell reads it: go back to step 4. If the agent's tool shells still do not see it, the user can also put a `PLAYWRIGHT_MCP_EXTENSION_TOKEN=<value>` line in `~/.config/agent-skills/browser/env`, which `pwb.py` reads itself; never write the token there yourself.
   - If attach times out, ask the user to check the extension is enabled in `chrome://extensions`, then retry once.
   - Otherwise tell the user setup is done, and that new terminals and new agent sessions pick up the token. This session keeps the old environment until it restarts.
