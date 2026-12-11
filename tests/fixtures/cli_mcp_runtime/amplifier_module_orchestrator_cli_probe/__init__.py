"""Finite test loop intentionally ignores hooks: concrete executors must guard."""
import json

from amplifier_core.message_models import ChatRequest, Message, ToolSpec

__amplifier_module_type__ = "orchestrator"


class ProbeLoop:
    async def execute(self, prompt, context, providers, tools, hooks, coordinator):
        await context.add_message({"role": "user", "content": prompt})
        provider = providers["cli-probe"]
        for _ in range(8):
            request = ChatRequest(messages=[Message.model_validate(m) for m in await context.get_messages()],
                tools=[ToolSpec(name=t.name, description=t.description, parameters=t.input_schema) for t in tools.values()])
            response = await provider.complete(request)
            calls = provider.parse_tool_calls(response)
            if not calls:
                text = "".join(block.text for block in response.content if block.type == "text")
                await context.add_message({"role": "assistant", "content": text})
                return text
            await context.add_message({"role": "assistant", "content": [],
                "tool_calls": [call.model_dump() for call in calls]})
            for call in calls:
                result = await tools[call.name].execute(call.arguments)
                await context.add_message({"role": "tool", "tool_call_id": call.id,
                    "content": json.dumps(result.model_dump(), default=str)})
        raise AssertionError("Finite local provider did not finish")


async def mount(coordinator, config):
    await coordinator.mount("orchestrator", ProbeLoop())
