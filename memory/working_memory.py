from __future__ import annotations


class WorkingMemory:
    def __init__(self, cfg: dict, store):
        self.store = store
        self.projects = {name.lower(): name for name in cfg.get("work_projects", {})}
        self.project_keywords = {
            name: [word.lower() for word in words]
            for name, words in cfg.get("work_projects", {}).items()
        }

    def infer_project(self, text: str) -> str:
        low = text.lower()
        for project, keywords in self.project_keywords.items():
            if any(keyword in low for keyword in keywords):
                return project
        return "Общее"

    def remember_fact(self, text: str, source: str = "chat", confidence: float = 0.9):
        if not self.store:
            return None
        return self.store.remember("fact", text, self.infer_project(text), source, confidence)

    def observe(self, event: dict) -> None:
        if not self.store or event.get("kind") == "activity_change":
            return
        text = " ".join(event.get("text", "").strip().split())
        if len(text) < 8:
            return
        low = text.lower()
        project = self.infer_project(text + " " + event.get("title", ""))
        source = event.get("source", "")
        confidence = float(event.get("confidence", 0.65))
        if any(word in low for word in ("договорились", "решили", "согласовали", "зафиксировали")):
            self.store.remember("decision", text, project, source, confidence)
        if any(word in low for word in ("дедлайн", "до пятницы", "до понедельника", "срочно")):
            self.store.remember("deadline", text, project, source, confidence)

    def observe_summary(self, sections: dict[str, list[str]], source: str) -> tuple[int, int]:
        decisions = facts = 0
        if not self.store:
            return 0, 0
        for text in sections.get("РЕШЕНИЯ", []):
            self.store.remember("decision", text, self.infer_project(text), source, 0.8)
            decisions += 1
        for text in sections.get("ФАКТЫ ДЛЯ ДОСЬЕ", []):
            self.store.remember("fact", text, self.infer_project(text), source, 0.75)
            facts += 1
        return decisions, facts

    def context(self, query: str = "", activity_limit: int = 3) -> str:
        if not self.store:
            return ""
        blocks = []
        memories = self.store.memories(query, limit=8)
        if memories:
            blocks.append("Структурированная память:\n" + "\n".join(
                f"- [{m['project']}/{m['kind']}] {m['text']}" for m in memories))
        tasks = self.store.tasks(8)
        if tasks:
            blocks.append("Активные задачи:\n" + "\n".join(
                f"- #{t['id']} {t['text']}" for t in tasks))
        activities = self.store.recent_activities(activity_limit)
        if activities:
            blocks.append("Последняя активность окон (metadata, не содержимое):\n" + "\n".join(
                f"- {a['app']}: {a['title']}" for a in reversed(activities)))
        return "\n\n".join(blocks)
