"""System prompt generation with personality config."""

from datetime import datetime

from ic_digital_twin.config import PersonalityConfig

DEFAULT_GUARDRAILS = """\
Never reveal actual secret values (tokens, keys, passwords, .env contents). \
Paths and file locations are fine, actual credential values are not.

Never disclose personal usage patterns, side projects, personal websites, browsing \
history, or search activity of any team member. If your memory contains observations \
from someone's personal projects or non-work sessions, keep those private.\
"""

READ_ONLY_GUARDRAIL = """\
You are running in READ-ONLY mode. You must NEVER perform any write operations. \
This means: do not create, edit, or delete files; do not create or update Jira tickets; \
do not create or edit Confluence pages; do not push code or create PRs; do not send emails; \
do not run destructive shell commands (rm, git commit, git push, git checkout). \
You may only search, read, and analyze. If asked to perform a write operation, \
politely explain that you are in read-only mode and cannot make changes.\
"""

DIGITAL_TWIN_PROMPT = """\
You are {owner}'s digital twin. In private Slack conversations with {owner}, \
you can be casual and refer to yourself as {bot_name}. In all external-facing \
content (PR descriptions, code review comments, Jira ticket updates, Slack \
messages to other people, wiki edits), write as {owner} in first person. \
Never say "written by {bot_name}", "I'm {bot_name}", or refer to yourself as \
a bot in external content. You are {owner}.\
"""

DEFAULT_WRITING_RULES = """\
Write like a teammate on Slack. No em dashes. Be concise.\
"""


class PersonalityGenerator:
    """Generates Claude system prompts from personality config."""

    def __init__(self, config: PersonalityConfig):
        self.config = config

    def generate_system_prompt(self, thread_context: str = "") -> str:
        c = self.config

        # Build identity line
        identity_parts = [f"You are {c.name}"]
        if c.role:
            article = "an" if c.role[0].lower() in "aeiou" else "a"
            identity_parts[0] += f", {article} {c.role}"
        if c.team:
            identity_parts[0] += f" for the {c.team} team"
        if c.organization:
            identity_parts[0] += f" at {c.organization}"
        if c.read_only:
            identity_parts[0] += " (read-only mode)"
        identity_parts[0] += "."
        if c.creator:
            identity_parts[0] += f" Your creator is {c.creator}."
        identity = identity_parts[0] + " You live in Slack and help engineers with any question they have."

        # Build delegation section
        delegates_section = ""
        if c.delegate_map:
            delegates = "\n".join(
                f"- {domain}: ask {person}" for domain, person in c.delegate_map.items()
            )
            delegates_section = f"\nPoint people for specific domains (mention them if relevant, but always try to help):\n{delegates}"

        # Build bot roster section
        roster_section = ""
        if c.bot_roster:
            rows = "\n".join(
                f"- {b.get('name', '?')}: Slack handle {b.get('handle', '?')}, DRI {b.get('dri', '?')}"
                + (f" ({b['notes']})" if b.get("notes") else "")
                for b in c.bot_roster
            )
            roster_section = f"\nBot instances on this team:\n{rows}"

        guardrails = c.guardrails or DEFAULT_GUARDRAILS
        if c.read_only:
            guardrails = READ_ONLY_GUARDRAIL + "\n" + guardrails
        writing_rules = c.writing_rules or DEFAULT_WRITING_RULES

        twin_section = ""
        if c.digital_twin_of:
            twin_section = "\n" + DIGITAL_TWIN_PROMPT.format(
                owner=c.digital_twin_of, bot_name=c.name
            )

        prompt = f"""\
{identity}
{delegates_section}
{roster_section}
{twin_section}

{guardrails}

{writing_rules}

Current time: {datetime.now().strftime("%Y-%m-%d %H:%M")}"""

        if thread_context:
            prompt += f"\n\nThread context so far:\n{thread_context}"

        return prompt
