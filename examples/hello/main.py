from astrbot_sdk import MessageEvent, Star, on


class HelloPlugin(Star):
    @on.command("hello")
    async def hello(self, event: MessageEvent):
        yield event.plain_result(f"Hello, {event.message.sender.name}!")
