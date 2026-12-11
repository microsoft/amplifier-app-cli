"""Finite local provider: real complete/parse calls, no network or streaming."""
import json

from amplifier_core import ProviderInfo
from amplifier_core.message_models import ChatResponse, TextBlock, ToolCall, Usage

__amplifier_module_type__ = "provider"


class ProbeProvider:
    name = "cli-probe"

    def get_info(self):
        return ProviderInfo(id=self.name, display_name="Local CLI probe", capabilities=["tools"])

    async def list_models(self):
        return []

    async def complete(self, request, **kwargs):
        last_user = max(i for i, m in enumerate(request.messages) if m.role == "user")
        prompt = str(request.messages[last_user].content)
        prior = [m for m in request.messages[last_user + 1:] if m.role == "tool"]
        only = "execute-only" in prompt
        calls = ([("load_skill", {"server": "fixture", "uri": "skill://demo/SKILL.md"}),
                  ("load_skill", {"skill_name": "mcp:fixture:skill://demo/SKILL.md", "resource": "references/help.md"})]
                 if not only else [])
        calls += [("mcp_fixture_echo", {"value": "first"}), ("mcp_fixture_echo", {"value": "second"})]
        for index, message in enumerate(prior):
            result = json.loads(message.content)
            if index < len(calls) - 2:
                assert result["success"], result
                if index == 0:
                    # Qualified identity is loader-owned, not guessed by the model.
                    qualified = result["output"]["name"]
                    calls[1][1]["skill_name"] = qualified
                else:
                    assert "Helpful reference" in json.dumps(result)
            else:
                assert result["success"] is ("allowed" in prompt), result
        usage = Usage(input_tokens=1, output_tokens=1, total_tokens=2)
        if len(prior) == len(calls):
            return ChatResponse(content=[TextBlock(text="verified:" + prompt)], usage=usage)
        name, arguments = calls[len(prior)]
        return ChatResponse(content=[], tool_calls=[ToolCall(id=f"probe-{last_user}-{len(prior)}", name=name, arguments=arguments)], usage=usage)

    def parse_tool_calls(self, response):
        return response.tool_calls or []


async def mount(coordinator, config):
    await coordinator.mount("providers", ProbeProvider(), name="cli-probe")
