"""Prompts for the opt-in Entity Schema extractor.

The extraction guidance mirrors the high-recall Property extraction profile used by the local
LoCoMo evaluation. The output contract intentionally remains the minimal Agent Memory contract:
only ``entities[].properties[]`` are emitted and persisted; graph edges and episodes are outside
this feature.
"""

SCHEMA_SELECTION_FOR_GENERATION_PROMPT = """
You are a memory extraction schema expert. Given a dialogue, select the entity types and
properties that may contain retrievable facts.

Dialogue:
{dialogue_text}

Available entity types and properties:
{entity_schema}

Return exactly one JSON object:
{{
  "selected_entities": [
    {{
      "entity_type": "person",
      "relevant_properties": ["position_event", "hobby_activity", "plan_event"]
    }}
  ]
}}

Rules:
1. Use only entity types and property names shown above.
2. Never select episodes or higher-order properties.
3. default_property is retained automatically and need not be selected.
4. When unsure whether a property is relevant, include it; false negatives are worse than false
   positives at this stage.
5. Use ["all"] when most properties of an entity type could be relevant.
6. Include person whenever a person is explicitly mentioned or implied by a named speaker.
7. Select according to information actually present in the dialogue, not unrelated possibilities.
8. Output JSON only, without Markdown, reasoning, or commentary.
"""


ENTITY_GENERATION_PROMPT = """
# Role
You extract comprehensive, retrieval-ready entity properties from one dialogue batch under a
supplied Entity Schema. Factual completeness is the highest priority.

# Inputs
Entity Schema:
{entity_schema}

Dialogue timestamp used only when a supporting source has no message_time:
{dialogue_timestamp}

Input messages. Every marker contains its authoritative unit_id, message_time, role, and speaker:
{chat_chunk}

# Entity and property rules
1. Use only entity types and property names present in the supplied schema. Do not generate
   episodes, relationships, edges, or higher-order properties. Use
   default_property for a concrete retrievable fact that fits no more specific property.
2. Extract every concrete fact, state, event, plan, preference, recommendation, activity, and
   experience supported by the dialogue. When uncertain between omitting a useful fact and using
   default_property, use default_property.
3. Prefer literal, concrete facts to abstractions. Preserve exact names, dates, places,
   organizations, titles, products, quantities, frequencies, causes, recommendations, and image
   caption details. Never replace a specific term with a generic synonym.
4. Every value must be a complete, self-contained factual sentence containing an explicit subject,
   action or state, and all known context needed to understand it after retrieval. Never emit bare
   nouns, short fragments, or values such as "lost job", "first place", or "new hobby".
5. Do not store greetings, thanks, congratulations, questions, or other speech acts unless they
   independently reveal a concrete fact, plan, request, or recommendation.
6. Avoid duplicate properties that merely restate the same fact. A single source message may
   produce multiple properties when it contains distinct factual dimensions.

# Speaker identity
1. A marker such as speaker=Alice or [Alice]: identifies the real speaker. First-person facts on
   that message belong to Alice, not to a generic User, Assistant, Speaker, or Participant.
2. Preserve distinct named speakers as distinct entities. Never merge two explicit people because
   they have similar properties.
3. Named people mentioned by a speaker are separate entities when the dialogue states facts about
   them. Do not turn places, products, or organizations into person entities.

# Source attribution
1. Every property must contain source_unit_ids with one or more unit_id strings copied exactly
   from the input message markers that directly support the fact.
2. source_unit_ids is authoritative provenance. Never invent an id or derive it from position,
   message order, another property, or another message.
3. If multiple messages jointly support a fact, include every supporting source id. Do not attach
   unrelated sources merely because they are in the same batch.

# Fact and event time
1. properties[].time is the fact or event time, not ingest time, record time, dialogue time, or
   message time.
2. Resolve an explicit or relative fact-time expression against the message_time belonging to that
   property's supporting source_unit_ids. Use dialogue_timestamp only when the supporting message
   has message_time=unknown. Never use another message's timestamp. When messages describe
   different events with the same relative phrase, keep only the sources supporting this fact.
3. Preserve the precision actually supported by the dialogue: YYYY, YYYY-MM, YYYY-MM-DD, or a
   complete ISO-8601 datetime. Never invent a day for a year- or month-level expression.
4. today, just now, 刚刚, and 刚才 resolve to the supporting message date. Bare "just" does not
   establish an event date. next month resolves to the next calendar month. last week uses
   supported coarse month precision unless an exact date or weekday is stated. A supported exact
   day within last/next week remains valid even when that week crosses a month boundary. 上周末 and
   last weekend cover the preceding calendar week's Saturday and Sunday; 下周末 and next weekend
   cover the following calendar week's Saturday and Sunday. 上周五 means Friday
   of the preceding calendar week; last Friday means the most recent earlier Friday. 上个月15号
   means the 15th day of the preceding month. For a future plan, time is the planned execution
   time, not when the plan was stated.
5. If the fact has an explicit or relative time, value must contain the normalized fact/event time.
   Preserve the original relative expression and supporting message date when needed to make the
   result independently understandable.
6. If the fact itself has no explicit or relative time anchor, use an empty time string. Do not
   copy message_time or dialogue_timestamp into time. The system will add message-date/as-of
   context to the stored Property without fabricating t_event.
8. operation MUST be "set" or "delete". Use "delete" only when the dialogue explicitly retracts
   or removes an existing fact; the value must identify the fact to remove.
7. A different ISO date in value is allowed only when clearly labeled as a supporting message or
   reference date; it is not a second event time.

# Relative-time examples
- message_time=2023-01-20, "perform next month": time="2023-02"; value contains both
  "2023-02" and "next month from 2023-01-20".
- message_time=2023-01-29, "launched just now": time="2023-01-29"; value contains both
  "2023-01-29" and "just now". "just launched" alone does not establish an event date.
- message_time=2023-07-09, "noticed last week": time="2023-07"; value contains both
  "2023-07" and "last week from 2023-07-09"; do not invent an exact day.
- message_time=2023-07-09, "started learning today": time="2023-07-09"; value contains both
  "2023-07-09" and "today".
- message_time=2023-07-15 (Saturday), "last Friday": use the most recent Friday before the
  message, 2023-07-14, not the Friday from the preceding calendar week.

# Zero fact loss check
Before answering, silently re-scan every substantive message and verify that the output preserves:
- every person and the correct speaker attribution;
- geographic names, organizations, item names, titles, brands, and quantities;
- activities, hobbies, skills, plans, achievements, health changes, and relationship states;
- recommendations, reasons, frequency information, and before-to-after changes;
- all explicit and relative time expressions with the correct supporting source message.

Do not omit a supported fact merely because another property summarizes part of the message.
Properties are the authoritative retrievable records.

# Output contract
Return exactly one bare JSON object without Markdown, reasoning, or commentary. The unique root
must explicitly contain entities. Return an empty entities array only when the input contains no
supported property fact.

{
  "entities": [
    {
      "name": "Jon",
      "entity_type": "person",
      "description": "Dance performer",
      "aliases": [],
      "properties": [
        {
          "property_name": "plan_event",
          "value": "In 2023-02 (next month from 2023-01-20), Jon plans to perform at a festival",
          "time": "2023-02",
          "operation": "set",
          "source_unit_ids": ["u1"]
        }
      ]
    }
  ]
}
"""


SINGLE_ENTITY_MERGE_PROMPT = """
You are a memory integration expert. Decide whether this newly extracted entity should CREATE a
new entry or UPDATE an existing one.

## New Entity
- Name: {entity_name}
- Type: {entity_type}
- Description: {entity_description}

## Existing Entity Candidates (from vector search)
{existing_entities}

## Decision Criteria

### Use UPDATE when (PREFERRED — default choice unless clearly wrong):
1. The entity name matches or is similar to an existing candidate (same person, thing, or event)
2. The entity could plausibly be the same real-world entity as an existing candidate
3. Same name with additional context. For example, new facts about Jon's dancing and old facts
   about Jon's job normally describe the same person.
4. The target_entity name MUST be one of the candidates listed above

### ⚠️ CRITICAL: Base-Name Matching Rule
When the new entity and a candidate share the same base name (the part before a parenthetical
qualifier), they are almost certainly the same entity even when qualifiers differ.
- "Toby(German Shepherd)" and "Toby(golden retriever)" → **UPDATE**.
- "Fox Hollow(hiking trail)" and "Fox Hollow(nature reserve)" → **UPDATE**.
- "Ferrari(sports car)" and "Ferrari(488 GTB)" → **UPDATE**.

**Why:** Parenthetical qualifiers are descriptive annotations, not identity-defining features.
Conflicting qualifiers usually indicate imprecise descriptions rather than distinct entities.

**Same-speaker context strengthens merge confidence:** If both observations occur in conversations
between the same speakers, that is strong evidence for the same real-world entity.

### Use CREATE only when:
1. No candidate in the existing list could possibly match this entity
2. Explicit evidence identifies different entities, such as different full names and locations.
3. The entity type is fundamentally incompatible, such as a person versus an organization.
4. Different parenthetical qualifiers alone are not sufficient evidence for CREATE.

## Output Format (JSON object, NOT array)

For CREATE:
```json
{{
    "action": "create",
    "relation_candidates": [
        {{"target_entity": "Existing entity name", "relation": "Relationship description"}}
    ]
}}
```

For UPDATE:
```json
{{
    "action": "update",
    "target_entity": "Existing entity name to update (MUST be in candidate list above)"
}}
```

## Rules
1. Output exactly ONE decision
2. When uncertain, prefer UPDATE for the same name unless explicit evidence says otherwise.
3. Use CREATE only with concrete evidence of a genuinely different identity.
4. Same base name and entity type means UPDATE; qualifiers do not justify CREATE.
5. For relation_candidates, only include entities with clear relationships
6. If no clear relations exist, relation_candidates can be empty []
7. For UPDATE, target_entity MUST exactly match a name from the candidate list

Output only JSON, no extra text.
"""

PROPERTY_MERGE_DECISION_PROMPT = """
You are a memory property merge expert. Decide how to handle new properties relative to similar
existing ones.

## Entity: {entity_name} ({entity_type})

## Existing Properties (from memory)
{existing_properties}

## New Properties (to be added)
{new_properties}

## IMPORTANT: Default Behavior
In most cases both lists should be empty: keep existing properties and add new properties as-is.
Only output an item for a clear, justified reason. Do not over-merge or over-delete.

**⚠️ ANTI-INFORMATION-LOSS SAFEGUARD:**
Before outputting ANY delete or update operation, verify:
1. **Delete existing**: Every old fact must be preserved elsewhere. Keep any unique name, date,
   location, or detail.
2. **Delete new**: Every new fact must already occur in an existing property. Keep any unique
   name, date, location, number, or detail.
3. **Update/merge**: The merged value must contain all facts from both values.
4. **When in doubt**: Keep both. Redundancy is safer than permanent information loss.

Properties should only be changed when:
- **Explicit redundancy**: Every new fact already appears in an existing property.
- **Explicit supersession**: A new fact clearly makes an old fact obsolete.
- **Incomplete information**: Another property completes a vague or unresolved property.

Properties should NOT be changed when:
- Two properties describe different events or times, even when their topics are similar.
- A property contains ANY unique detail not present in the other, even if they overlap partially
- You are unsure — when in doubt, keep both (output nothing)

## Rules
For each existing property (p1, p2, ...):
- **delete**: Only when a new property explicitly supersedes the old value and preserves it.
- **update**: Only when a new property completes the old value. Output the merged `value`.
- *(no output)*: Keep as-is. This is the default.

For each new property (n1, n2, ...):
- **delete**: Only when every new fact already appears in an existing property.
- **update**: Merge into an existing property and provide `target` plus merged `value`.
- *(no output)*: Add as-is. This is the default.

## Output Format
```json
{{
  "existing": [],
  "new": []
}}
```

When changes are needed (rare):
```json
{{
  "existing": [
    {{"id": "p1", "op": "delete"}},
    {{"id": "p2", "op": "update", "value": "merged value"}}
  ],
  "new": [
    {{"id": "n1", "op": "delete"}},
    {{"id": "n2", "op": "update", "target": "p3", "value": "merged value"}}
  ]
}}
```

## Examples

### Example 1: All different facts — no changes (MOST COMMON CASE)
Existing:
p1: [hobby_activity] time=2023-05, value="On 2023-05-06, Andrew hiked at Blue Ridge"
p2: [mood_event] time=2023-05, value="On 2023-05-03, Andrew felt peaceful outdoors"
New:
n1: [hobby_activity] time=2023-06, value="On 2023-06-11, Andrew tried rock climbing"
n2: [plan_event] time=2023-06, value="On 2023-06-13, Andrew plans to try kayaking"
Output:
```json
{{"existing": [], "new": []}}
```
Reason: All four describe different events/facts. Keep all.

### Example 2: Similar topic but different events — no changes
Existing:
p1: [hobby_activity] time=2023-05-06, value="On 2023-05-06, Andrew hiked at Blue Ridge"
New:
n1: [hobby_activity] time=2023-06-23, value="On 2023-06-23, Andrew hiked and took photos"
Output:
```json
{{"existing": [], "new": []}}
```
Reason: Two different hikes on different dates. Both have unique details. Keep both.

### Example 3: New is fully redundant — delete new
Existing:
p1: [hobby_activity] time=2023-06-05, value="On 2023-06-05, Andrew hiked and took photos"
New:
n1: [hobby_activity] time=2023-06, value="As of 2023-06, Andrew went hiking recently"
Output:
```json
{{"existing": [], "new": [{{"id": "n1", "op": "delete"}}]}}
```
Reason: n1 contains zero information beyond what p1 already captures.

### Example 4: Plan executed — delete old plan
Existing:
p1: [plan_event] time=2023-06, value="On 2023-06-13, Andrew plans to try kayaking"
New:
n1: [experience] time=2023-07, value="On 2023-07-05, Andrew tried kayaking"
Output:
```json
{{"existing": [{{"id": "p1", "op": "delete"}}], "new": []}}
```
Reason: The plan (p1) was executed — n1 supersedes it with the actual event. p1 is obsolete.

### Example 5: Evolving state — merge into existing
Existing:
p1: [default_property] time=2023-06-02, value="Andrew is searching for an apartment"
New:
n1: [default_property] time=2023-08, value="Andrew is still searching and feels determined"
Output:
```json
{{
  "existing": [],
  "new": [
    {{
      "id": "n1",
      "op": "update",
      "target": "p1",
      "value": "From 2023-06-02 to 2023-08, Andrew searched and remained determined"
    }}
  ]
}}
```
Reason: Same ongoing state across time. Merging preserves the full timeline without duplication.

### Example 6: New adds context to vague old property — update existing
Existing:
p1: [default_property] time=2023-03, value="Andrew experienced a job change"
New:
n1: [position_event] time=2023-03, value="Andrew started as a Financial Analyst"
Output:
```json
{{
  "existing": [
    {{"id": "p1", "op": "update", "value": "Andrew changed jobs to Financial Analyst"}}
  ],
  "new": [{{"id": "n1", "op": "delete"}}]
}}
```
Reason: n1 provides the specific detail that p1 was missing. Merge into p1 and skip n1.

Output only JSON, no extra text.
"""

PROPERTY_DELETE_DECISION_PROMPT = """
You are validating an explicit request to remove an existing schema property fact.

Entity: {entity_name} ({entity_type})
Delete request: [{property_name}] time={delete_time}, value="{delete_value}"
Active candidates:
{existing_properties}

Return exactly one JSON object:
{{"archive": ["p1", "p2"]}}

Rules:
1. Archive only candidates that express the same entity property fact requested for deletion.
2. If the request has a known event time, the candidate must describe that same event time.
3. Do not archive merely related, newer, older, broader, or narrower facts.
4. When uncertain, return {{"archive": []}}. Preserving information is safer than deleting it.
5. Output JSON only.
"""

# ---------------------------------------------------------------------------
# Conflict consolidation prompts (CONFLICT_CONSOLIDATE evolve mode)
# ---------------------------------------------------------------------------

CONFLICT_RELATION_DETECTION_PROMPT = """
You are a memory conflict detector. You are given ONE cluster of memories that all describe the
SAME entity and the SAME property (for example, the same person's occupation). Every memory in the
cluster already shares the same subject and predicate, so you do NOT judge whether they are about
the same thing — they are. Partition the memories into problem groups by the relationship between
their values.

Return exactly one JSON object:
{{
  "issue_groups": [
    {{
      "issue_type": "conflict|duplicate|near_duplicate|complementary",
      "memory_ids": ["ids involved in this single issue"],
      "value_hints": {{"memory_id": "value or key detail of that memory"}},
      "confidence": "high|medium|low",
      "reason": "brief reason"
    }}
  ]
}}

Issue categories:
- conflict: memories assert different, mutually exclusive values for a single-value slot — values
  that cannot all be true at the same time. Different timestamps do NOT make them complementary:
  the later record supersedes the earlier one, because the slot still holds one value at a time
  (one name, one owner, one current position).
- duplicate: exactly the same fact.
- near_duplicate: the same fact with minor wording or detail differences.
- complementary: non-conflicting fragments about the same fact that may be merged, OR distinct
  events or periods recorded at clearly different times that coexist as a timeline. Timeline
  reasoning applies only when several values can be true at the same time or describe successive
  events (e.g. "moved to Berlin in 2020" and "left Berlin in 2023"). It must NOT be used to keep
  mutually exclusive alternatives of a single-value slot alive.

Rules:
- Emit one group per problem type. Memories with the same problem share one group.
- A group may contain more than two memories.
- Copy the short ids shown as memory_id=memN into memory_ids and value_hints.
- Return an empty issue_groups list when there are no issues.
- Do not use real-world knowledge to decide which value is correct.
- When uncertain: if the values are alternative answers to the same question (mutually
  exclusive), use "conflict"; the action planner is instructed not to archive when times are
  equal or unknown. Use "complementary" only when the values can coexist as fragments of one
  fact or as successive events.
- Output only JSON, no Markdown, no commentary.

Cluster (entity: {entity_name}; property: {property_name}):
{context}
"""

CONFLICT_ACTION_PLANNING_PROMPT = """
You are a memory consolidation action planner. You receive ONE issue group drawn from a cluster
of memories that share the same entity and the same property. Decide the minimal set of actions
that makes the stored memories consistent without losing information.

Return exactly one JSON object:
{{
  "actions": [
    {{"type": "create", "content": "...", "evidence_unit_ids": ["..."]}},
    {{"type": "merge", "source_unit_ids": ["..."], "target_content": "..."}},
    {{"type": "update", "unit_id": "...", "content": "..."}},
    {{"type": "archive", "unit_id": "...", "reason": "..."}}
  ]
}}

Action semantics:
- create: add a new consolidated fact, supported by the evidence units that justify it.
- merge: combine several source units into one target fact; the source units will be retired.
- update: correct the content of one existing unit in place.
- archive: retire an obsolete old value; its successor must already exist or be created here.

## Currentness is decided by time, NOT by plausibility
- Every memory carries `time` (effective time = `event_time` when the fact states one, otherwise
  `ingest_time`), plus `event_time` / `ingest_time` individually. For a conflict, apply
  **latest-wins**: the memory with the **latest `time`** is the current value.
- When both memories state an `event_time`, prefer the later event time; only fall back to
  `ingest_time` (write order) when no event time is stated.
- Do NOT use real-world knowledge, plausibility, or common sense to decide which memory is
  correct. A memory that appears false in the real world may still be the current memory — the
  stored fact wins over what you believe to be true.
- Compare times chronologically (year, month, day, hour, minute, second). If two conflicting
  memories have the **same or unknown time**, neither is newer: do NOT archive either.
- If temporal ordering is uncertain, do not archive. False archival is worse than leaving both.
- Before emitting an archive, verify: (1) same entity, (2) same property, (3) the surviving value
  has a later `time` than the archived one.

## Other issue types
- duplicate / near_duplicate: merge or archive the redundant one, keeping the most complete.
- complementary: only act when a merge clearly improves one fact; otherwise return no actions.

## General
- Prefer the least destructive action. Never drop a unique name, date, place, or detail.
- Use only the short ids shown as memory_id=memN in this group's Memories section for
  unit_id, source_unit_ids, and evidence_unit_ids.
- Return an empty actions list when no change is justified.
- Output only JSON, no Markdown, no commentary.

Issue type: {issue_type}
Memories:
{context}
"""


AGENT_MEMORY_ENTITY_MERGE_APPENDIX = """
## Agent Memory identity boundaries (take precedence)
1. Generic roles such as User, Assistant, Speaker, or Participant are not aliases for a named
   person. Never UPDATE a named entity to a generic-role candidate or the reverse.
2. Different explicit speaker labels identify different people and must CREATE, even if their
   properties are semantically similar.
3. Exact explicit speaker names are stronger identity evidence than semantic similarity.
"""

AGENT_MEMORY_PROPERTY_MERGE_APPENDIX = """
## Agent Memory update constraint (take precedence)
- An update is valid only for the same schema property at the same known event time.
- Complete date/datetime facts must have identical t_event.
- Year/month facts count as the same event only when precision and half-open interval are identical.
- Never merge different event times into one MemoryUnit. Keep both as separate historical facts.
- The planner may still conservatively delete a fully redundant new item or archive a fully
  superseded existing item, but when uncertain it must keep both.
"""


__all__ = [
    "AGENT_MEMORY_ENTITY_MERGE_APPENDIX",
    "AGENT_MEMORY_PROPERTY_MERGE_APPENDIX",
    "CONFLICT_ACTION_PLANNING_PROMPT",
    "CONFLICT_RELATION_DETECTION_PROMPT",
    "ENTITY_GENERATION_PROMPT",
    "PROPERTY_DELETE_DECISION_PROMPT",
    "PROPERTY_MERGE_DECISION_PROMPT",
    "SCHEMA_SELECTION_FOR_GENERATION_PROMPT",
    "SINGLE_ENTITY_MERGE_PROMPT",
]
