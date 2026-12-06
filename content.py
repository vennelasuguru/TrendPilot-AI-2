import os, json, requests

def generate_post(topic, source=""):
    api_key=os.getenv("AI_API_KEY") or os.getenv("OPENAI_API_KEY")
    base=os.getenv("AI_BASE_URL","https://api.openai.com/v1").rstrip("/")
    model=os.getenv("AI_MODEL","gpt-4.1-mini")
    if not api_key:
        raise RuntimeError("AI_API_KEY is missing. Add an OpenAI-compatible API key to .env.")
    prompt=f"""Create one high-quality Instagram single-image social post based on this live trend.
Trend: {topic}
Source: {source}
Return JSON only with keys caption, hashtags (array of 8-12 strings without #), image_prompt.
Rules: concise engaging caption, factual and not misleading, no invented statistics, useful brand-safe tone.
Image prompt: create ONE original photorealistic editorial social-media image, no collage, no grid, no slide, no text, no logos, vertical 4:5 composition."""
    r=requests.post(base+"/chat/completions",
      headers={"Authorization":f"Bearer {api_key}","Content-Type":"application/json"},
      json={"model":model,"temperature":0.75,"response_format":{"type":"json_object"},
            "messages":[{"role":"system","content":"You are an expert social media strategist and visual art director."},
                        {"role":"user","content":prompt}]},timeout=90)
    if not r.ok: raise RuntimeError(f"AI API HTTP {r.status_code}: {r.text[:2000]}")
    data=json.loads(r.json()["choices"][0]["message"]["content"])
    data["caption"]=str(data.get("caption","")).strip()
    data["hashtags"]=[str(x).lstrip("#").strip() for x in data.get("hashtags",[]) if str(x).strip()]
    data["image_prompt"]=str(data.get("image_prompt","")).strip()
    if not data["caption"] or not data["image_prompt"]: raise RuntimeError("AI returned incomplete post content")
    return data
