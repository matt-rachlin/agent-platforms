import os
import time

from playwright.async_api import async_playwright

from .base import Tool, ToolResult

MAX_OUTPUT = 10_000


class BrowserTool(Tool):
    def __init__(self, screenshot_dir: str = "."):
        self._screenshot_dir = screenshot_dir

    @property
    def name(self) -> str:
        return "browser"

    @property
    def description(self) -> str:
        return (
            "Interact with web pages using a headless Chromium browser. Use this tool when "
            "you need to fetch web page content, take screenshots, click interactive elements, "
            "fill form fields, or execute JavaScript on a page. Each call launches a fresh "
            "browser instance that is closed after the action completes, so state does not "
            "persist between calls. Supported actions: 'navigate' fetches page text, "
            "'screenshot' saves a full-page PNG, 'click' clicks an element by CSS selector, "
            "'fill' enters text into a form field, 'evaluate' runs arbitrary JavaScript. "
            "Text output is truncated to 10,000 characters. Returns a ToolResult with "
            "success=false if the action is unknown, required parameters are missing, "
            "navigation times out, or the selector is not found."
        )

    @property
    def parameters_schema(self) -> dict:
        return {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["navigate", "screenshot", "click", "fill", "evaluate"],
                    "description": (
                        "The browser action to perform. One of: 'navigate' (load a URL and "
                        "return page text), 'screenshot' (load a URL and save a full-page "
                        "PNG), 'click' (click an element by CSS selector), 'fill' (type "
                        "text into a form field), 'evaluate' (run a JavaScript expression "
                        "and return its result)."
                    ),
                },
                "url": {
                    "type": "string",
                    "description": (
                        "The URL to navigate to. Required for 'navigate' and 'screenshot' "
                        "actions. Optional for 'click', 'fill', and 'evaluate' — if provided, "
                        "the browser navigates to this URL before performing the action."
                    ),
                },
                "selector": {
                    "type": "string",
                    "description": (
                        "A CSS selector identifying the target element on the page. Required "
                        "for 'click' and 'fill' actions. Must match exactly one visible "
                        "element. Example: 'button#submit', 'input[name=\"email\"]'."
                    ),
                },
                "value": {
                    "type": "string",
                    "description": (
                        "The text value to type into the selected form field. Only used with "
                        "the 'fill' action. The field is cleared before the value is entered."
                    ),
                },
                "expression": {
                    "type": "string",
                    "description": (
                        "A JavaScript expression to evaluate in the page context. Required "
                        "for the 'evaluate' action. The expression's return value is "
                        "serialized to a string. Example: 'document.title'."
                    ),
                },
                "wait_for": {
                    "type": "string",
                    "description": (
                        "A CSS selector to wait for before extracting content, with a 10-second "
                        "timeout. Optional for 'navigate' and 'screenshot' actions. Useful for "
                        "pages that load content dynamically after the initial DOM is ready."
                    ),
                },
            },
            "required": ["action"],
        }

    async def execute(self, params: dict) -> ToolResult:
        action = params.get("action", "")
        if not action:
            return ToolResult(success=False, output="", error="action is required")

        try:
            async with async_playwright() as p:
                browser = await p.chromium.launch(headless=True)
                try:
                    page = await browser.new_page()
                    return await self._run_action(page, action, params)
                finally:
                    await browser.close()
        except Exception as e:
            return ToolResult(success=False, output="", error=str(e))

    async def _run_action(self, page, action: str, params: dict) -> ToolResult:
        url = params.get("url")
        selector = params.get("selector")
        wait_for = params.get("wait_for")

        if action == "navigate":
            if not url:
                return ToolResult(success=False, output="", error="url is required")
            await page.goto(url, wait_until="domcontentloaded", timeout=30000)
            if wait_for:
                await page.wait_for_selector(wait_for, timeout=10000)
            text = await page.inner_text("body")
            if len(text) > MAX_OUTPUT:
                text = text[:MAX_OUTPUT] + f"\n... (truncated at {MAX_OUTPUT} chars)"
            return ToolResult(success=True, output=text)

        elif action == "screenshot":
            if not url:
                return ToolResult(success=False, output="", error="url is required")
            await page.goto(url, wait_until="domcontentloaded", timeout=30000)
            if wait_for:
                await page.wait_for_selector(wait_for, timeout=10000)
            filename = f"screenshot_{int(time.time())}.png"
            filepath = os.path.join(self._screenshot_dir, filename)
            os.makedirs(self._screenshot_dir, exist_ok=True)
            await page.screenshot(path=filepath, full_page=True)
            return ToolResult(success=True, output=f"Screenshot saved to {filename}")

        elif action == "click":
            if not selector:
                return ToolResult(success=False, output="", error="selector is required")
            if url:
                await page.goto(url, wait_until="domcontentloaded", timeout=30000)
            await page.click(selector, timeout=10000)
            await page.wait_for_load_state("domcontentloaded")
            text = await page.inner_text("body")
            if len(text) > MAX_OUTPUT:
                text = text[:MAX_OUTPUT] + f"\n... (truncated at {MAX_OUTPUT} chars)"
            return ToolResult(success=True, output=text)

        elif action == "fill":
            if not selector:
                return ToolResult(success=False, output="", error="selector is required")
            value = params.get("value", "")
            if url:
                await page.goto(url, wait_until="domcontentloaded", timeout=30000)
            await page.fill(selector, value, timeout=10000)
            return ToolResult(success=True, output=f"Filled '{selector}' with value")

        elif action == "evaluate":
            expression = params.get("expression", "")
            if not expression:
                return ToolResult(success=False, output="", error="expression is required")
            if url:
                await page.goto(url, wait_until="domcontentloaded", timeout=30000)
            result = await page.evaluate(expression)
            output = str(result)
            if len(output) > MAX_OUTPUT:
                output = output[:MAX_OUTPUT] + f"\n... (truncated at {MAX_OUTPUT} chars)"
            return ToolResult(success=True, output=output)

        else:
            return ToolResult(
                success=False,
                output="",
                error=f"Unknown action: {action}. Use: navigate, screenshot, click, fill, evaluate",
            )
