import os
p = r"D:\V AI\backend\services\clip_assembler.py"
with open(p) as f:
    content = f.read()

# Find the _make_hook method and replace it
start_idx = content.find('    def _make_hook')
end_idx = content.find('    def _create_zip', start_idx)
assert start_idx != -1 and end_idx != -1, "Method boundaries not found"

new_method = '''    def _make_hook(self, moment) -> Optional[str]:
        """Generate a contextual, factually-accurate hook caption using Ollama LLM."""
        seg = (moment.transcript_segment or '').strip()
        desc = (moment.description or '').strip()
        if not seg and not desc:
            return "Watch this gaming moment!"
        
        # Try Ollama for contextual hook generation (up to 2 attempts)
        for attempt in range(2):
            try:
                import urllib.request, json, socket
                socket.setdefaulttimeout(30)
                temp = 0.5 if attempt == 0 else 0.3  # lower temp on retry
                prompt = (
                    "You are a gaming clip hook generator. Given a transcript from a gaming stream, "
                    "create a short hook caption (5-12 words) for a video clip.\\n"
                    "STRICT RULES:\\n"
                    "- ONLY state facts that are directly supported by the transcript.\\n"
                    "- Do NOT invent outcomes, victories, relationships, motivations, or events.\\n"
                    "- Do NOT add information not present in the transcript.\\n"
                    "- Use proper capitalization and punctuation.\\n"
                    "- Make it engaging but factual.\\n"
                    "- 5-12 words maximum. One concise sentence.\\n"
                    "- Questions are OK only if they reflect the actual moment.\\n"
                    "Respond with ONLY the hook text, nothing else.\\n\\n"
                    "Transcript: %s\\n"
                    "Description: %s" % (seg[:500], desc[:200])
                )
                payload = json.dumps({
                    "model": "gemma2:9b",
                    "prompt": prompt,
                    "stream": False,
                    "options": {"temperature": temp, "num_predict": 30}
                }).encode()
                req = urllib.request.Request(
                    "http://127.0.0.1:11434/api/generate",
                    data=payload,
                    headers={"Content-Type": "application/json"}
                )
                with urllib.request.urlopen(req, timeout=30) as resp:
                    result = json.loads(resp.read().decode())
                    hook = result.get("response", "").strip().strip('"').strip("'")
                    hook = hook.split('\\n')[0].strip()
                    
                    # Validate: 3-12 words, grammatically complete
                    words = hook.split()
                    if 3 <= len(words) <= 12:
                        # Basic grammar check: must end with punctuation or be a question
                        if hook.endswith(('.', '!', '?')) or len(words) >= 5:
                            return hook
            except Exception as e:
                logger.warning(f"Ollama hook generation attempt {attempt+1} failed: {e}")
        
        # Fallback: extract a meaningful phrase from transcript
        filler = {'um', 'uh', 'like', 'you', 'know', 'i', 'the', 'a', 'an', 'is', 'it',
                  'to', 'of', 'and', 'or', 'but', 'so', 'just', 'really', 'very', 'oh',
                  'my', 'god', 'yeah', 'ok', 'okay', 'what', 'that', 'this', 'he', 'she',
                  'we', 'they', 'them', 'his', 'her', 'our', 'your'}
        words = seg.split()
        meaningful = [w for w in words if w.lower().strip('.,!?') not in filler]
        if len(meaningful) >= 4:
            snippet = ' '.join(meaningful[:6])
        elif len(meaningful) >= 2:
            snippet = ' '.join(meaningful[:4])
        else:
            snippet = ' '.join(words[:6])
        snippet = snippet.strip('.,!?')
        if snippet and len(snippet.split()) >= 3:
            snippet = snippet[0].upper() + snippet[1:]
            if not snippet.endswith(('.', '!', '?')):
                snippet += '.'
            return snippet
        
        # Safe generic fallback
        return "Watch this gaming moment!"
'''

content = content[:start_idx] + new_method + '\n' + content[end_idx:]
with open(p, "w") as f:
    f.write(content)
print("Updated _make_hook method")
