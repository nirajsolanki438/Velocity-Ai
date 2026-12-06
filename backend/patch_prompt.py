p = r"D:\V AI\backend\services\clip_assembler.py"
content = open(p).read()

old_prompt = '''                    "You are a gaming clip hook generator. Given a transcript from a gaming stream, "
                    "create a short hook caption (5-12 words) for a video clip.\\n"
                    "STRICT RULES:\\\\n"
                    "- ONLY state facts that are directly supported by the transcript.\\\\n"
                    "- Do NOT invent outcomes, victories, relationships, motivations, or events.\\\\n"
                    "- Do NOT add information not present in the transcript.\\\\n"
                    "- Use proper capitalization and punctuation.\\\\n"
                    "- Make it engaging but factual.\\\\n"
                    "- 5-12 words maximum. One concise sentence.\\\\n"
                    "- Questions are OK only if they reflect the actual moment.\\\\n"
                    "Respond with ONLY the hook text, nothing else.\\\\n\\\\n"
                    "Transcript: %s\\\\n"
                    "Description: %s" % (seg[:500], desc[:200])'''

new_prompt = '''                    "You are a gaming clip hook generator. Given a transcript from a gaming stream, "
                    "create a short hook caption (5-12 words) for a video clip.\\n"
                    "STRICT RULES:\\\\n"
                    "- ONLY rephrase or quote what was actually said.\\\\n"
                    "- NEVER invent outcomes, results, victories, or conclusions.\\\\n"
                    "- NEVER add facts not in the transcript.\\\\n"
                    "- If the transcript says 'you are doing it', do NOT say 'he did it'.\\\\n"
                    "- Use proper capitalization and punctuation.\\\\n"
                    "- Make it engaging but factual.\\\\n"
                    "- 5-12 words maximum. One concise sentence.\\\\n"
                    "- Questions OK only if the transcript raises that question.\\\\n"
                    "Respond with ONLY the hook text, nothing else.\\\\n\\\\n"
                    "Transcript: %s\\\\n"
                    "Description: %s" % (seg[:500], desc[:200])'''

assert old_prompt in content, "Old prompt not found"
content = content.replace(old_prompt, new_prompt)
with open(p, "w") as f:
    f.write(content)
print("Updated prompt")
