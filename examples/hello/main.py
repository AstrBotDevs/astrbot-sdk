from astrbot_plugin import MessageEvent, Star, on


class HelloPlugin(Star[dict[str, str] | None]):
    @on.command("hello")
    async def hello(self, event: MessageEvent):
        greeting = (self.config or {}).get("greeting", "Hello")
        yield event.plain_result(f"{greeting}, {event.message.sender.name}!")
