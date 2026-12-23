"""What the operator console talks to.

Operators sign in with a password and get a session cookie. The cookie is
SameSite=Strict, and every change also needs a header that other sites
cannot send.
"""

from datetime import timedelta
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Cookie, Depends, Header, HTTPException, Query, Request, Response
from pydantic import BaseModel, Field

from groundline.actions import Action, Event, customer_text
from groundline.actions import Status as ActionStatus
from groundline.config import Settings
from groundline.conversations import Conversation, Message, State, Summary
from groundline.limits import network
from groundline.news import ANY
from groundline.operators import SESSION, Operator
from groundline.services import Key, Services, Text, Use, Version, Wait

COOKIE = "groundline_session"
_PATH = "/v1/console"


class SignIn(BaseModel):
    login: str = Field(max_length=100)
    password: str = Field(max_length=200)


class Inbox(BaseModel):
    version: str = ""
    conversations: list[Summary]


class ActionView(Action):
    events: list[Event]


class Thread(BaseModel):
    version: str = ""
    conversation: Conversation
    messages: list[Message]
    actions: list[ActionView]


class OperatorMessage(BaseModel):
    text: Text
    key: Key | None = None


class Decision(BaseModel):
    approve: bool
    note: str = Field(default="", max_length=1000)


Token = Annotated[str | None, Cookie(alias=COOKIE)]


async def _operator(use: Use, token: Token = None) -> Operator:
    operator = await use.operators.of_session(token) if token else None
    if operator is None:
        raise HTTPException(401, "Sign in first.")
    return operator


async def _same_site(x_groundline: Annotated[str | None, Header()] = None) -> None:
    """A custom header makes browsers ask for permission first, and other sites get none."""
    if x_groundline != "console":
        raise HTTPException(403, "The X-Groundline header is missing.")


Me = Annotated[Operator, Depends(_operator)]


async def _approver(me: Me) -> Operator:
    if me.role != "approver":
        raise HTTPException(403, "Only an approver may decide about actions.")
    return me


Approver = Annotated[Operator, Depends(_approver)]


def router(settings: Settings) -> APIRouter:
    r = APIRouter(prefix=_PATH, tags=["console"])
    change = [Depends(_same_site)]
    cookie: dict[str, Any] = {
        "key": COOKIE,
        "path": _PATH,
        "httponly": True,
        "samesite": "strict",
        "secure": not settings.insecure_cookies,
    }

    @r.post("/session", dependencies=change)
    async def sign_in(use: Use, body: SignIn, request: Request, response: Response) -> Operator:
        address = network(request.client.host if request.client else None)
        window = timedelta(minutes=15)
        if not (
            await use.limits.allow(f"sign-in:{address}", 30, window)
            and await use.limits.allow(f"sign-in:{address}:{body.login.lower()}", 10, window)
        ):
            raise HTTPException(429, "Too many attempts. Try again in 15 minutes.")
        signed_in = await use.operators.sign_in(body.login.replace("\0", ""), body.password)
        if signed_in is None:
            raise HTTPException(401, "Wrong login or password.")
        operator, token = signed_in
        response.set_cookie(value=token, max_age=int(SESSION.total_seconds()), **cookie)
        return operator

    @r.get("/session")
    async def who_am_i(me: Me) -> Operator:
        return me

    @r.delete("/session", status_code=204, dependencies=change)
    async def sign_out(use: Use, response: Response, token: Token = None) -> None:
        if token:
            await use.operators.sign_out(token)
        response.delete_cookie(**cookie)

    @r.get("/conversations")
    async def inbox(
        use: Use,
        me: Me,
        state: State | None = None,
        limit: Annotated[int, Query(ge=1, le=200)] = 100,
        version: Version = None,
        wait: Wait = 0,
    ) -> Inbox:
        async def load() -> Inbox:
            return Inbox(conversations=await use.conversations.browse(state, limit))

        found = await use.news.newer(ANY, load, version, wait)
        if found is None:
            raise HTTPException(204)
        found[0].version = found[1]
        return found[0]

    @r.get("/conversations/{id}")
    async def thread(use: Use, me: Me, id: UUID, version: Version = None, wait: Wait = 0) -> Thread:
        async def load() -> Thread:
            conversation = await use.conversations.get(id)
            if conversation is None:
                raise HTTPException(404, "No such conversation.")
            actions = await use.actions.browse(None, 50, conversation_id=id)
            return Thread(
                conversation=conversation,
                messages=await use.conversations.messages(id),
                actions=[
                    ActionView(**a.model_dump(), events=await use.actions.events(a.id))
                    for a in actions
                ],
            )

        found = await use.news.newer(str(id), load, version, wait)
        if found is None:
            raise HTTPException(204)
        found[0].version = found[1]
        return found[0]

    @r.post("/conversations/{id}/take", status_code=204, dependencies=change)
    async def take(use: Use, me: Me, id: UUID) -> None:
        """Answer yourself. The assistant stops at once, even in the middle of a reply."""
        if not await use.conversations.take(id, me):
            await _not_yours(use, id)

    @r.post("/conversations/{id}/give-back", status_code=204, dependencies=change)
    async def give_back(use: Use, me: Me, id: UUID) -> None:
        if not await use.conversations.give_back(id, me):
            await _not_yours(use, id)

    @r.post("/conversations/{id}/messages", status_code=202, dependencies=change)
    async def write(use: Use, me: Me, id: UUID, body: OperatorMessage) -> None:
        if not await use.conversations.write(id, me, body.text, body.key):
            await _not_yours(use, id)

    @r.get("/actions")
    async def list_actions(
        use: Use,
        me: Me,
        status: ActionStatus | None = None,
        limit: Annotated[int, Query(ge=1, le=200)] = 50,
    ) -> list[Action]:
        """Oldest first. `preview` is what the shop system said when the request was made."""
        return await use.actions.browse(status, limit)

    @r.get("/actions/{id}")
    async def get_action(use: Use, me: Me, id: UUID) -> ActionView:
        action = await use.actions.get(id)
        if action is None:
            raise HTTPException(404, "No such action.")
        return ActionView(**action.model_dump(), events=await use.actions.events(id))

    @r.post("/actions/{id}/decision", dependencies=change)
    async def decide(use: Use, me: Approver, id: UUID, body: Decision) -> Action:
        """Approve or reject. An approved action is carried out by the worker."""
        if body.approve:
            action = await use.actions.approve(id, me.login, body.note)
        else:
            text = customer_text(use.policies, "rejected")
            action = await use.actions.reject(id, me.login, body.note, text)
        return action or await _not_waiting(use, id)

    @r.post("/actions/{id}/retry", dependencies=change)
    async def retry(use: Use, me: Approver, id: UUID) -> Action:
        """Run a failed action again. It cannot take effect twice."""
        return await use.actions.retry(id, me.login) or await _not_waiting(use, id)

    return r


async def _not_yours(use: Services, id: UUID) -> None:
    conversation = await use.conversations.get(id)
    if conversation is None:
        raise HTTPException(404, "No such conversation.")
    who = f"{conversation.operator} has it" if conversation.operator else "take it first"
    raise HTTPException(409, f"The conversation is not yours: {who}.")


async def _not_waiting(use: Services, id: UUID) -> Action:
    action = await use.actions.get(id)
    if action is None:
        raise HTTPException(404, "No such action.")
    raise HTTPException(409, f"The action is {action.status}.")
