"""Twilio <Gather> adapter for the stateless phone server.

Every Twilio webhook is one short request: the server loads the call (CallSession snapshot), runs one step
(greeting, a caller turn, a transfer result) and answers with TwiML. This IO object only collects what the
session says during that step; `twiml()` turns those sentences plus the session's next Action into:
  listen   -> <Gather input="speech"> with the sentences inside
  transfer -> the sentences, then <Dial> to the owner (whisper briefing on answer)
  end      -> the sentences, then <Hangup>
Nothing is kept in memory between webhooks, so it runs the same on one server or on AWS Lambda.
"""

from __future__ import annotations

from urllib.parse import quote

from twilio.twiml.voice_response import Dial, Gather, VoiceResponse


class TwilioIO:
    buffered = True  # the whole reply is spoken at once (no "still working" filler mid-reply)
    can_transfer = True

    def __init__(self, settings, call_sid: str, hints: list[str] | None = None) -> None:
        self.s = settings
        self.call_sid = call_sid
        self.hints = ", ".join(h[:100] for h in (hints or [])[:400])
        self.interrupted = False
        self.out: list[str] = []

    # ---------------------------------------------------------------- session side
    def say(self, sentence: str) -> None:
        if sentence.strip():
            self.out.append(sentence)

    async def drain(self) -> None:
        return None

    async def close(self) -> None:
        return None

    # ---------------------------------------------------------------- TwiML
    def _say_all(self, node) -> None:
        for sentence in self.out:
            node.say(sentence, voice=self.s.twilio_voice, language=self.s.twilio_language)
        self.out = []

    def twiml(self, action, base_url: str) -> str:
        r = VoiceResponse()
        if action.kind == "listen":
            g = Gather(
                input="speech",
                action=f"{base_url}/twilio/gather",
                method="POST",
                speech_timeout="auto",
                timeout=max(3, int(round(action.timeout or 10))),
                language=self.s.twilio_language,
                speech_model=self.s.twilio_speech_model,
                action_on_empty_result=True,
                hints=self.hints or None,
            )
            self._say_all(g)
            r.append(g)
        elif action.kind == "transfer":
            self._say_all(r)
            d = Dial(action=f"{base_url}/twilio/dial-status", method="POST", timeout=int(action.timeout or 20))
            d.number(action.number, url=f"{base_url}/twilio/whisper?sid={quote(self.call_sid)}", method="POST")
            r.append(d)
        else:  # end
            self._say_all(r)
            r.hangup()
        return str(r)

    def whisper_twiml(self, briefing: str) -> str:
        """Played to the owner when they pick up, before the caller is bridged (ES-2)."""
        r = VoiceResponse()
        r.say(briefing or "Incoming call from your phone assistant.", voice=self.s.twilio_voice,
              language=self.s.twilio_language)
        return str(r)
