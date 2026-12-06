import os
p = r"D:\V AI\backend\services\clip_assembler.py"
with open(p) as f:
    content = f.read()

old_method = '''    def _make_hook(self, moment) -> Optional[str]:
        seg = (moment.transcript_segment or '').strip()
        desc = (moment.description or '').strip()
        if not seg and not desc:
            return None
        # Build a short hook from the transcript segment
        words = seg.split()
        # Pick up to 8 words
        snippet = ' '.join(words[:8]).strip('.,!?')
        if snippet:
            # Format as an engaging question/exclamation
            hook = snippet.upper()
            if len(hook.split()) <= 12:
                return hook
        if desc and len(desc.split()) <= 12:
            return desc.upper()
        return None'''

new_method = '''    def _make_hook(self, moment) -> Optional[str]:
        """Generate a contextual hook caption using Ollama LLM with fallback."""
        seg = (moment.transcript_segment or '').strip()
        desc = (moment.description or '').strip()
        if not seg and not desc:
            return "Watch this moment!"
        
        # Try Ollama for contextual hook generation
        try:
            import urllib.request, json, socket
            socket.setdefaulttimeout(30)
            prompt = (
                "You are a gaming clip hook generator. Given a transcript segment from a gaming stream, "
                "create a short, engaging hook caption (5-12 words) that captures the key moment. "
                "Rules:\\n"
                "- Accurately represent what happened, never invent events\\n"
                "- Use proper capitalization and punctuation\\n"
                "- Make it engaging and natural\\n"
                "- 5-12 words maximum\\n"
                "- One concise sentence\\n"
                "Respond with ONLY the hook text, nothing else.\\n\\n"
                "Transcript: %s\\n"
                "Description: %s" % (seg[:500], desc[:200])
            )
            payload = json.dumps({
                "model": "gemma2:9b",
                "prompt": prompt,
                "stream": False,
                "options": {"temperature": 0.7, "num_predict": 30}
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
                if hook and 3 <= len(hook.split()) <= 12:
                    return hook
        except Exception as e:
            logger.warning(f"Ollama hook generation failed: {e}. Using fallback.")
        
        # Fallback: extract meaningful words from transcript
        filler = {'um', 'uh', 'like', 'you', 'know', 'i', 'the', 'a', 'an', 'is', 'it',
                  'to', 'of', 'and', 'or', 'but', 'so', 'just', 'really', 'very', 'oh',
                  'my', 'god', 'yeah', 'ok', 'okay', 'what', 'that', 'this', 'he', 'she'}
        words = seg.split()
        meaningful = [w for w in words if w.lower().strip('.,!?') not in filler]
        if len(meaningful) >= 3:
            snippet = ' '.join(meaningful[:8])
        else:
            snippet = ' '.join(words[:8])
        snippet = snippet.strip('.,!?')
        if snippet:
            snippet = snippet[0].upper() + snippet[1:]
            if not snippet.endswith(('.', '!', '?')):
                snippet += '!'
            return snippet
        if desc:
            return desc[0].upper() + desc[1:] if desc else "Watch this moment!"
        return "Watch this moment!"'''

assert old_method in content, "Old method not found"
content = content.replace(old_method, new_method)
with open(p, "w") as f:
    f.write(content)
print("Updated _make_hook in clip_assembler.py")
