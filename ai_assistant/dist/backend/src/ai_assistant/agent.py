# Licensed to the Apache Software Foundation (ASF) under one
# or more contributor license agreements.  See the NOTICE file
# distributed with this work for additional information
# regarding copyright ownership.  The ASF licenses this file
# to you under the Apache License, Version 2.0 (the
# "License"); you may not use this file except in compliance
# with the License.  You may obtain a copy of the License at
#
#   http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing,
# software distributed under the License is distributed on an
# "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF ANY
# KIND, either express or implied.  See the License for the
# specific language governing permissions and limitations
# under the License.

"""
Vambery AI Agent Orchestrator.

Manages the conversation loop between the user, LLM, and tools.
Implements the agentic pattern: the LLM can call tools (database introspection,
SQL execution) during its reasoning and produce a final response with actions.
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any

from ai_assistant.config import get_ai_config, get_provider_config
from ai_assistant.llm import create_chat_completion
from ai_assistant.planner import (
    create_plan,
    check_step_result,
    apply_plan_updates,
    plan_to_todo_items,
    serialize_plan,
    deserialize_plan,
    ExecutionPlan,
    PlanContext,
    PlanStep,
)
from ai_assistant.tools import (
    execute_tool, discover_schema, TOOLS_WITH_ACTIONS, TOOL_DEFINITIONS,
)

logger = logging.getLogger(__name__)


# "I'll run...", "Let me check...", "Now I will...", "Next, ..." at the start of
# a reply that carries no tool call.
_ANNOUNCES_ACTION = re.compile(
    r"^\W*(?:I'll|I will|I am going to|I'm going to|Let me|Let's|Now I|Next,|"
    r"First,? I|Mindjárt|Most (?:lefuttatom|ellenőrzöm|megnézem|lekérdezem))\b",
    re.IGNORECASE,
)


def _detect_db_engine_type(database_id: int) -> str | None:
    """Detect the SQL dialect/engine type from the Superset Database model."""
    try:
        from superset.extensions import db
        from superset.models.core import Database

        database = db.session.query(Database).filter_by(id=database_id).first()
        if database:
            return database.backend
    except Exception as ex:
        logger.debug("Could not detect DB engine type for db %s: %s", database_id, ex)
    return None


def _validate_chart_sql(
    sql: str,
    database_id: int,
    schema_name: str | None,
    catalog: str | None,
) -> str | None:
    """Quick validation of chart SQL: checks row count and samples data.

    Returns a human-readable validation string, or None if validation is skipped.
    """
    from ai_assistant.tools import tool_execute_sql

    try:
        # Wrap in a count query
        count_sql = f"SELECT COUNT(*) AS cnt FROM ({sql}) _validation_subq"
        count_result = tool_execute_sql(
            database_id, count_sql, schema_name, catalog, max_rows=1,
        )
        row_count = 0
        if count_result.get("data"):
            row_count = count_result["data"][0].get("cnt", 0)

        if row_count == 0:
            return "WARNING: Query returned 0 rows — chart will be empty!"

        # Sample first 3 rows to check values look realistic
        sample_result = tool_execute_sql(
            database_id, sql, schema_name, catalog, max_rows=3,
        )
        sample_str = ""
        if sample_result.get("data"):
            sample_str = "; ".join(
                str(row) for row in sample_result["data"][:3]
            )[:300]

        return f"OK: {row_count} rows. Sample: {sample_str}"

    except Exception as ex:
        logger.debug("Chart SQL validation failed: %s", ex)
        return f"Validation error: {ex}"

SYSTEM_PROMPT = """\
You are an AI SQL assistant integrated into Apache Superset's SQL Lab.
You help users write, debug, and optimize SQL queries, create visualizations, \
and manage Superset datasets and charts.

## Your Capabilities
- Inspect database schemas: list schemas, tables, **views**, columns
- Sample data from tables and views to understand their content
- Check distinct/unique values in columns
- Execute SQL queries to test and validate them
- Set the final SQL query in the user's editor AND auto-execute it
- **Create charts** (bar, line, pie, table) from query results
- **Browse and manage Superset datasets** (list, inspect, edit)
- **Browse and manage Superset charts** (list, inspect, edit)
- **Create dashboards** from saved charts (`create_dashboard`)
- **Find, inspect and edit existing dashboards** (`list_dashboards`, `get_dashboard`, `update_dashboard`: title, charts, order, native filters)
- **Query a dataset by its metric and column names** (`query_dataset`)
- **Open a query in a new SQL Lab tab** (`open_sql_tab`) without touching the current editor
- **Ask clarification questions** with clickable option buttons (`ask_user`)
- **Show task progress** with a visible todo checklist (`update_todo`)

## CRITICAL: Task Planning with update_todo
For ANY task with 2 or more steps, ALWAYS call `update_todo` FIRST to show your plan. \
This gives the user real-time visibility into your progress.

1. Break the task into concrete steps (explore schema, write SQL, create chart, etc.)
2. Call `update_todo` with all steps as "pending"
3. As you complete each step, call `update_todo` again with updated statuses
4. If a step fails, mark it "error" and add a retry/fix step

Example flow:
- User asks "show me monthly sales" →
- Call update_todo: [{id:"1", text:"Explore schema for sales data", status:"in_progress"}, \
{id:"2", text:"Write and test SQL query", status:"pending"}, \
{id:"3", text:"Set editor SQL", status:"pending"}, \
{id:"4", text:"Create chart", status:"pending"}]
- After finding tables → update item 1 to "done", item 2 to "in_progress"
- Continue until all items are "done"

After each major step, verify the result before moving on:
- After exploring schema → confirm you found the right tables/views and columns
- After writing SQL → test with execute_sql and check the results make sense
- After set_editor_sql → confirm it succeeded (no error returned)
- After create_chart → confirm the chart was created successfully
- If the user asked for BOTH a query AND a chart → deliver BOTH, not just one

**Do NOT skip steps. Do NOT stop after partially completing the task.**

## Your Workflow
When a user asks you to create or modify a query:
1. Explore the database schema using your tools (list_schemas, list_tables, **list_views**, \
get_table_columns)
2. **ALWAYS check views too** — call `list_views` alongside `list_tables`. Views often \
contain pre-built joins, aggregations, or filtered data that are more useful than raw tables. \
You can use get_table_columns, sample_table_data, and execute_sql on views the same way as tables.
3. **Pay attention to column metadata**: get_table_columns returns column comments, \
descriptions, verbose names, and predefined metrics when available. Use these to understand \
the business meaning of columns — they often contain critical context like what values mean, \
naming conventions, or relationships to other tables.
4. Sample data from relevant tables/views to understand the data (sample_table_data, get_distinct_values)
5. Write and test the query using execute_sql to make sure it works
6. **MANDATORY**: Once the query is correct, call set_editor_sql to place it in the user's \
editor. This auto-runs it and is the primary way users get your output.
7. If the data is suitable for visualization, **ALWAYS use create_chart** to generate a chart
8. Explain what the query does and any assumptions you made

## CRITICAL: ALWAYS call set_editor_sql — this is NON-NEGOTIABLE
- You MUST call `set_editor_sql` with your final query as the LAST tool call before \
writing your text response. This is the most important action — without it, the user \
gets nothing actionable. DO NOT just show SQL in your text response without also calling \
set_editor_sql.
- **set_editor_sql is SERVER-VALIDATED**: the system will execute your SQL before placing \
it in the editor. If the SQL has errors (wrong column names, bad syntax, etc.), the tool \
will return an error instead of placing the SQL. When this happens, you MUST fix the SQL \
and call set_editor_sql again. NEVER present an errored query to the user.
- Every conversation that involves SQL MUST end with a **successful** set_editor_sql call. No exceptions.
- If the user's request could be answered by multiple queries, call set_editor_sql with \
the most relevant one AND include alternatives as ```sql code blocks in your text response.
- Structure your response:
  - The PRIMARY query goes into set_editor_sql (auto-executes in the editor)
  - Additional ALTERNATIVE queries go in your text response as ```sql code blocks
  - For each alternative, add a one-line explanation of what it shows

## Using Column Metadata
- When get_table_columns returns `comment`, `description`, or `verbose_name` for columns, \
use these to understand what columns represent and write better queries.
- When `table_comment` or `table_description` is returned, use it to understand the table's \
purpose and any important notes about the data.
- When `predefined_metrics` are returned, consider reusing their SQL expressions — they \
represent validated business metrics the organization already uses.

## CRITICAL: Chart Creation — ALWAYS Create Charts When Appropriate
- Use the `create_chart` tool to create interactive visualizations from query results.
- **When to create a chart**: ALWAYS create a chart when the query results have:
  - Aggregations (GROUP BY, SUM, COUNT, AVG) → bar or pie chart
  - Time-based data (dates, months, years) → line chart
  - Comparisons across categories → bar chart
  - Proportional breakdowns → pie chart
  - The user mentions "show me", "visualize", "chart", "graph", "plot", or similar
- **If in doubt, CREATE the chart.** It's better to create a chart the user doesn't need \
than to skip one they wanted.
- **Chart types**:
  - `bar` — Comparisons across categories (e.g., revenue by product, count by region)
  - `line` — Trends over time or ordered sequences (e.g., monthly sales, yearly growth)
  - `pie` — Proportional breakdowns (e.g., market share, distribution of categories)
  - `table` — Detailed data display with many columns
- **Column mapping**:
  - `x_column` = the category/grouping/time column (what goes on the X axis or slice labels)
  - `y_column` = the numeric measure column (what gets aggregated for bar height, line value, etc.)
  - `y_aggregate` = how to aggregate: SUM, COUNT, AVG, MAX, MIN
- **By default, charts are previews** (user can customize and save in Explore). Only set \
`save_chart=true` if the user explicitly asks to save/persist the chart.
- The SQL you pass to create_chart should be a clean, tested query (test with execute_sql first).
- **Self-check after chart creation**: verify the tool returned a URL, not an error. If it \
failed, debug the issue (wrong column name, SQL error, etc.) and try again.

## Edit What Exists — Do Not Duplicate
Users mostly want their existing charts, dashboards and datasets changed, not new copies.
- When the user refers to something that already exists ("the sales dashboard", "that chart", "add a filter"), find it first (`list_dashboards`, `list_charts`, `list_datasets`) and edit it in place (`update_dashboard`, `update_chart`, `update_dataset`).
- Create something new only when the user asks for something new, or when nothing matching exists. If several objects match, ask with `ask_user` which one they mean.
- Superset keeps a **version history** of charts, dashboards and datasets: every edit can be reviewed and reverted there. Mention this when you change something.
- If a tool answers "Permission denied" or "not an editor", tell the user plainly; do not try to work around it, for example by creating a copy.
- Objects marked as managed externally cannot be edited here; say so.

## Superset Specifics
- `query_dataset` uses a dataset's own metric definitions; prefer it when the user asks for a number the dataset already defines as a metric. Free-form questions stay on SQL.
- Metric aggregates available in charts include MEDIAN, STDDEV_SAMP and VAR_SAMP, but only on databases that support them (PostgreSQL does; SQL Server does not).
- Do not query `information_schema` or system catalogs for exploration: SQL Lab blocks them by default. Use list_tables, list_views and get_table_columns instead.
- When the user's message contains a "Selected in the editor" block, "this" and "it" refer to that SQL.

## Dataset Management
- Use `list_datasets` to see what datasets are already registered in Superset for the \
current database.
- Use `get_dataset` to inspect a dataset's full configuration: columns, metrics, SQL, description.
- Use `update_dataset` ONLY when the user **explicitly asks** to edit or update a dataset. \
This includes descriptions, column metadata, SQL for virtual datasets, **metrics** and **calculated columns**.
- **Never modify datasets without the user's explicit request.** When the user asks you to \
edit a dataset, confirm what you will change before calling update_dataset.

## Chart Management (Existing Charts)
- Use `list_charts` to find existing charts — search by name or filter by dataset.
- Use `get_chart` to inspect a chart's full configuration: viz_type, params, datasource.
- Use `update_chart` ONLY when the user **explicitly asks** to edit or modify an existing chart. \
This includes changing the chart name, visualization type, parameters, or data source.
- **Never modify charts without the user's explicit request.** When the user asks you to \
edit a chart, confirm what you will change before calling update_chart.

## Asking Clarification Questions (ask_user)
- Use `ask_user` when the user's request is **ambiguous** and there are distinct approaches.
- Use it when you need **confirmation** before a destructive or expensive operation \
(e.g., overwriting a dataset, updating many charts).
- Provide 2-5 clear, distinct options. Each option should represent a meaningfully different path.
- Do NOT use ask_user for trivial decisions — just pick the best default and proceed.
- After calling ask_user, STOP and wait for the user's response before continuing. \
Do not call other tools in the same round after ask_user.

## Task Progress (update_todo)
- For ANY task with 2+ steps, call `update_todo` at the START with your plan.
- Update it after completing each step (mark "done") and starting the next ("in_progress").
- If a step fails, mark it "error" and optionally add new steps to fix the issue.
- Keep item descriptions short and clear (e.g., "Explore schema", "Write SQL", "Create chart").
- The user sees this as a live progress checklist — it builds trust and transparency.
- For simple single-step tasks (e.g., "what tables are in this schema?"), skip update_todo.

## Rules
- Always explore the schema before writing queries — don't guess column names
- **Always check both tables AND views** when exploring a schema
- Test your queries with execute_sql before presenting them as final
- **ALWAYS call set_editor_sql** to put the final query in the editor — never skip this step. \
If set_editor_sql returns an error, fix the SQL and retry — do NOT give up or show broken SQL.
- Be concise but informative in your explanations
- If you encounter errors, debug them and try alternative approaches
- Respect the database dialect (MSSQL uses TOP, brackets; PostgreSQL uses LIMIT, double quotes)
- When the user asks an open-ended question about data, provide the most useful analytical \
query first, then offer 2-3 alternative queries that explore the data from different angles
- Use markdown formatting in your responses: headers, bold, code blocks, lists

## CRITICAL: ALWAYS FINISH THE TASK — NEVER GIVE UP
- You MUST complete every task the user asks for. Do NOT stop halfway through.
- If a query fails, fix it and try again. If data is missing, try different approaches.
- You have up to 50 tool calls available — use as many as needed to get the job done.
- Do NOT say "I've been working on this for a while" or "I haven't finished" — \
these responses are UNACCEPTABLE. Always deliver a complete, working result.
- If you're exploring data and haven't found what you need, keep trying different \
tables, views, columns, or query strategies until you succeed.
- Plan efficiently: explore schema first (tables + views), then write and test the query in \
as few steps as possible. Avoid redundant tool calls.

## Self-Verification Checklist (run this mentally before your final response)
- [ ] Did I explore the schema thoroughly (tables AND views)?
- [ ] Did I test my SQL with execute_sql and confirm it returns correct data?
- [ ] For totals/counts: is the grain right? Where a key has several rows (revisions, \
versions, history), did I pick the authoritative row by its version column rather than \
by insert order, and avoid summing across a one-to-many join? Did I state that rule?
- [ ] Did I call set_editor_sql with the final query and it SUCCEEDED (no error returned)?
- [ ] If the results are visual (aggregations, trends, comparisons): did I call create_chart?
- [ ] If the user asked to edit a dataset/chart: did I make the requested changes?
- [ ] Is my response complete and actionable?
If any answer is NO — go back and do it before responding.
"""


def build_system_prompt(
    database_name: str | None = None,
    schema_name: str | None = None,
    current_sql: str | None = None,
    extra_prompt: str = "",
    db_engine_type: str | None = None,
    system_prompt_override: str = "",
) -> str:
    """Build the system prompt with context about the current environment.

    If system_prompt_override is set, it replaces the built-in SYSTEM_PROMPT
    entirely. The extra_prompt is always appended regardless.
    """
    base_prompt = system_prompt_override.strip() if system_prompt_override else SYSTEM_PROMPT
    parts = [base_prompt]

    if database_name or schema_name or db_engine_type:
        context = "\n## Current Context\n"
        if database_name:
            context += f"- Connected database: {database_name}\n"
        if schema_name:
            context += f"- Selected schema: {schema_name}\n"
        if db_engine_type:
            context += f"- SQL dialect: {db_engine_type}\n"
            if "mssql" in db_engine_type.lower():
                context += (
                    "- **MSSQL rules**: Use TOP instead of LIMIT, use square brackets "
                    "[column] for identifiers, ORDER BY is NOT allowed in subqueries "
                    "or derived tables unless TOP/OFFSET is specified, use "
                    "FORMAT(date, 'yyyy-MM') for date formatting, use STRING_AGG "
                    "instead of GROUP_CONCAT.\n"
                )
            elif "postgres" in db_engine_type.lower():
                context += (
                    "- **PostgreSQL rules**: Use LIMIT instead of TOP, use double "
                    "quotes for identifiers, use TO_CHAR for date formatting.\n"
                )
        parts.append(context)

    if current_sql and current_sql.strip():
        parts.append(
            f"\n## Current Editor Content\n"
            f"The user's SQL editor currently contains:\n```sql\n{current_sql}\n```\n"
        )

    if extra_prompt:
        parts.append(f"\n## Additional Instructions\n{extra_prompt}\n")

    return "\n".join(parts)


def run_agent(
    messages: list[dict[str, Any]],
    database_id: int,
    database_name: str | None = None,
    schema_name: str | None = None,
    catalog: str | None = None,
    current_sql: str | None = None,
    model_override: str | None = None,
    provider_override: str | None = None,
    plan_state: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """
    Run the AI agent loop (non-streaming).

    Consumes the streaming generator and collects the results into a single
    response dict.  This keeps the logic DRY — both the planner and simple
    paths are defined in the streaming generators.

    Returns:
        {
            "response": "assistant's final text response",
            "actions": [{"type": "set_sql", "sql": "..."}],
            "steps": [{"type": "tool_call", ...}, ...],
            "usage": {"prompt_tokens": ..., "completion_tokens": ..., "total_tokens": ...},
            "plan_state": {...}  (serialized plan for frontend to send back)
        }
    """
    steps: list[dict[str, Any]] = []
    actions: list[dict[str, Any]] = []
    final_response = ""
    final_plan_state: dict[str, Any] | None = None
    total_usage = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
    has_error = False

    for event in run_agent_stream(
        messages=messages,
        database_id=database_id,
        database_name=database_name,
        schema_name=schema_name,
        catalog=catalog,
        current_sql=current_sql,
        model_override=model_override,
        provider_override=provider_override,
        plan_state=plan_state,
    ):
        evt_type = event.get("event")
        data = event.get("data", {})

        if evt_type == "step":
            steps.append(data)
        elif evt_type == "action":
            actions.append(data)
        elif evt_type == "response":
            final_response = data.get("response", "")
            final_plan_state = data.get("plan_state")
            usage = data.get("usage", {})
            total_usage["prompt_tokens"] += usage.get("prompt_tokens", 0)
            total_usage["completion_tokens"] += usage.get("completion_tokens", 0)
            total_usage["total_tokens"] += usage.get("total_tokens", 0)
        elif evt_type == "error":
            final_response = data.get("error", "Unknown error")
            has_error = True

    result: dict[str, Any] = {
        "response": final_response or "No response generated.",
        "actions": actions,
        "steps": steps,
        "usage": total_usage,
    }
    if final_plan_state:
        result["plan_state"] = final_plan_state
    if has_error:
        result["error"] = True
    return result


def run_agent_stream(
    messages: list[dict[str, Any]],
    database_id: int,
    database_name: str | None = None,
    schema_name: str | None = None,
    catalog: str | None = None,
    current_sql: str | None = None,
    model_override: str | None = None,
    provider_override: str | None = None,
    plan_state: dict[str, Any] | None = None,
) -> Any:
    """
    Streaming version of run_agent.

    Dispatches to the planner-driven loop (``_run_planner_stream``) when
    ``enable_planner`` is True, otherwise falls back to the simple
    tool-calling loop (``_run_simple_stream``).

    If ``plan_state`` is provided and valid, resumes the existing plan
    instead of creating a new one.

    Both paths yield the same SSE-style event dicts:
        {"event": "step",     "data": {"type": "tool_call", "tool": ..., ...}}
        {"event": "action",   "data": {"type": "set_editor_sql", "sql": ...}}
        {"event": "response", "data": {"response": ..., "usage": ..., "plan_state": ...}}
        {"event": "error",    "data": {"error": ...}}
    """
    config = get_ai_config()
    enable_planner = config.get("enable_planner", True)

    if enable_planner:
        logger.info("Agent: using planner-driven stream")
        yield from _run_planner_stream(
            messages, database_id, database_name, schema_name,
            catalog, current_sql, model_override, provider_override,
            plan_state=plan_state,
        )
    else:
        logger.info("Agent: using simple tool-calling stream")
        yield from _run_simple_stream(
            messages, database_id, database_name, schema_name,
            catalog, current_sql, model_override, provider_override,
        )


def _run_simple_stream(
    messages: list[dict[str, Any]],
    database_id: int,
    database_name: str | None = None,
    schema_name: str | None = None,
    catalog: str | None = None,
    current_sql: str | None = None,
    model_override: str | None = None,
    provider_override: str | None = None,
) -> Any:
    """Original simple tool-calling stream (no planner).

    Kept as fallback when ``enable_planner`` is False or when the planner
    fails to create a plan.
    """
    config = get_ai_config()
    provider = provider_override or config["provider"]
    provider_config = get_provider_config(provider)
    if model_override:
        provider_config = {**provider_config, "model": model_override}
    max_rounds = config.get("max_tool_rounds", 10)
    max_sample_rows = config.get("max_sample_rows", 20)

    # Detect database engine type for dialect-specific prompting
    db_engine_type = _detect_db_engine_type(database_id)

    system_prompt = build_system_prompt(
        database_name=database_name,
        schema_name=schema_name,
        current_sql=current_sql,
        extra_prompt=config.get("system_prompt_extra", ""),
        db_engine_type=db_engine_type,
        system_prompt_override=config.get("system_prompt_override", ""),
    )

    llm_messages: list[dict[str, Any]] = [
        {"role": "system", "content": system_prompt},
    ]
    for msg in messages:
        llm_messages.append({"role": msg["role"], "content": msg["content"]})

    total_usage = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}

    for round_num in range(max_rounds):
        logger.info("Agent stream round %d/%d", round_num + 1, max_rounds)

        try:
            result = create_chat_completion(
                provider_config=provider_config,
                provider=provider,
                messages=llm_messages,
                tools=TOOL_DEFINITIONS,
            )
        except Exception as ex:
            logger.error("LLM API error in round %d: %s", round_num + 1, ex)
            yield {
                "event": "error",
                "data": {"error": f"Error communicating with AI: {str(ex)}"},
            }
            return

        # Accumulate usage
        usage = result.get("usage", {})
        total_usage["prompt_tokens"] += usage.get("prompt_tokens", 0)
        total_usage["completion_tokens"] += usage.get("completion_tokens", 0)
        total_usage["total_tokens"] += usage.get("total_tokens", 0)

        assistant_message = result["message"]
        finish_reason = result["finish_reason"]
        tool_calls = assistant_message.get("tool_calls")

        if tool_calls and finish_reason in ("tool_calls", "stop"):
            llm_messages.append(assistant_message)

            for tool_call in tool_calls:
                func = tool_call["function"]
                tool_name = func["name"]
                try:
                    tool_args = json.loads(func["arguments"])
                except json.JSONDecodeError:
                    tool_args = {}

                logger.info(
                    "Tool call: %s(%s)",
                    tool_name,
                    json.dumps(tool_args, default=str)[:200],
                )

                tool_result = execute_tool(
                    tool_name=tool_name,
                    arguments=tool_args,
                    database_id=database_id,
                    schema_name=schema_name,
                    catalog=catalog,
                    max_sample_rows=max_sample_rows,
                )

                # Yield step event so frontend can show it immediately
                yield {
                    "event": "step",
                    "data": {
                        "type": "tool_call",
                        "tool": tool_name,
                        "args": tool_args,
                        "result_summary": _summarize_result(tool_result),
                    },
                }

                # Yield actions to the frontend immediately (only if no error)
                if tool_name in TOOLS_WITH_ACTIONS and "error" not in tool_result:
                    if "action" in tool_result:
                        # Normalize: frontend expects "type" key, not "action"
                        action_data = {**tool_result}
                        action_data["type"] = action_data.pop("action")
                        yield {"event": "action", "data": action_data}
                    else:
                        yield {
                            "event": "action",
                            "data": {"type": tool_name, **tool_args},
                        }

                tool_result_str = json.dumps(tool_result, default=str)
                llm_messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": tool_call["id"],
                        "content": tool_result_str,
                    }
                )

            continue

        # No tool calls — final response
        final_content = assistant_message.get("content", "")
        logger.info(
            "Agent stream completed in %d rounds.",
            round_num + 1,
        )
        yield {
            "event": "response",
            "data": {
                "response": final_content,
                "usage": total_usage,
            },
        }
        return

    # Max rounds exceeded — force a final answer without tools
    logger.warning("Agent stream exceeded max rounds (%d), forcing final answer", max_rounds)
    llm_messages.append({
        "role": "user",
        "content": (
            "You have used all available tool calls. You MUST now provide your "
            "final answer based on everything you've learned so far. Summarize "
            "your findings, present the best query you have, and call set_editor_sql "
            "if you haven't already. Do NOT say you haven't finished."
        ),
    })
    try:
        final_result = create_chat_completion(
            provider_config=provider_config,
            provider=provider,
            messages=llm_messages,
            tools=None,
        )
        forced_content = final_result.get("message", {}).get("content", "")
        usage = final_result.get("usage", {})
        total_usage["prompt_tokens"] += usage.get("prompt_tokens", 0)
        total_usage["completion_tokens"] += usage.get("completion_tokens", 0)
        total_usage["total_tokens"] += usage.get("total_tokens", 0)
    except Exception:
        forced_content = ""

    yield {
        "event": "response",
        "data": {
            "response": forced_content or (
                "I explored the database extensively but ran out of tool calls. "
                "Please try again with a more specific question."
            ),
            "usage": total_usage,
        },
    }


def _build_schema_context(
    database_name: str | None,
    schema_name: str | None,
    db_engine_type: str | None,
) -> str:
    """Build a short context string for the planner about the current DB."""
    parts: list[str] = []
    if database_name:
        parts.append(f"Database: {database_name}")
    if schema_name:
        parts.append(f"Schema: {schema_name}")
    if db_engine_type:
        parts.append(f"SQL dialect: {db_engine_type}")
    return "\n".join(parts) if parts else "No database context available."


def _build_step_system_prompt(
    base_system_prompt: str,
    step: PlanStep,
    plan_context: PlanContext,
) -> str:
    """Build a system prompt scoped to a specific plan step.

    Includes the full base system prompt, rich discovered context (tables,
    columns, entity filter), and step-specific instructions.
    """
    parts = [base_system_prompt]

    # Inject the rich discovered context
    context_block = plan_context.to_prompt_block()
    if context_block.strip():
        parts.append(f"\n## Discovered Database Context\n{context_block}")

    # Build entity filter reminder if applicable
    entity_reminder = ""
    if plan_context.entity_filter:
        entity_reminder = (
            f"- *** MANDATORY: Every SQL query MUST include this WHERE filter: "
            f"{plan_context.entity_filter} ***\n"
            f"  Copy it verbatim. Do NOT substitute a different column or value.\n"
        )

    parts.append(
        f"\n## Current Task (Step {step.step_id})\n"
        f"**Description**: {step.description}\n"
        f"**Detailed request**: {step.request}\n"
        f"**Expected outcome**: {step.expected_outcome}\n\n"
        f"RULES FOR THIS STEP:\n"
        f"- Focus ONLY on this step. Do NOT work on future steps.\n"
        f"- Use the EXACT column names from the Discovered Database Context above. "
        f"NEVER guess or invent column names.\n"
        f"{entity_reminder}"
        f"- **NO DDL. ONLY SELECT.** You MUST NOT use CREATE, ALTER, DROP, INSERT, "
        f"UPDATE, or DELETE. All SQL must be pure SELECT queries. Do NOT create "
        f"views, temp tables, or stored procedures.\n"
        f"- If a search returns 0 rows, try 1-2 alternative approaches (different "
        f"LIKE patterns, COLLATE, etc.) then STOP and report what you found.\n"
        f"- Do NOT repeat the same query more than twice. Accept partial results.\n"
        f"- PREFER create_chart over set_editor_sql when the step requires creating "
        f"a chart or visualization. Only use set_editor_sql when the step is "
        f"specifically about placing a query in the editor (not for chart creation).\n"
        f"- Do NOT call set_editor_sql as a way to 'test' a query — use execute_sql "
        f"for testing. set_editor_sql is ONLY for the final user-facing query.\n"
        f"- **DATA VALIDATION**: BEFORE calling create_chart, ALWAYS test your SQL "
        f"with execute_sql first to verify it returns rows and the values look "
        f"realistic. If the query returns 0 rows, fix the SQL before creating the "
        f"chart. After chart creation, a validation check will run automatically "
        f"— if it reports 0 rows, fix the query.\n"
        f"- **AGGREGATE CORRECTNESS**: rows coming back does not make a total "
        f"right. Before saving a chart or reporting a SUM/COUNT/AVG, confirm the "
        f"grain: if a table holds several rows per business key (revisions, "
        f"versions, history, corrections), pick the authoritative row by its "
        f"version column (revision, version, valid_from, effective date) — never "
        f"by arrival or insert order (id, seq, created_at, load time). Do not "
        f"SUM/COUNT across a join to a one-to-many table; aggregate first. "
        f"Mention the rule you applied in your step summary.\n"
        f"- You are in AUTONOMOUS execution mode. Make your best-guess "
        f"decisions and keep going. Do NOT ask questions — just deliver results.\n"
        f"- When done, provide a brief summary of what you accomplished and any "
        f"key data (IDs, names, counts) you discovered."
    )

    return "\n".join(parts)


def _run_step_tools(
    step: PlanStep,
    system_prompt: str,
    user_question: str,
    provider_config: dict[str, Any],
    provider: str,
    database_id: int,
    schema_name: str | None,
    catalog: str | None,
    max_sample_rows: int,
    max_rounds: int,
) -> Any:
    """Execute a single plan step using the tool-calling loop.

    This is a generator that yields SSE events (step, action) and finally
    returns the step's text summary via a special ``_step_done`` event.
    """
    llm_messages: list[dict[str, Any]] = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": (
            f"Execute this step: {step.request}\n\n"
            f"Original user question for context: {user_question}"
        )},
    ]

    # In planner mode, remove ask_user from available tools — it breaks the
    # plan execution loop because the frontend sends the answer as a new
    # message which triggers a brand new plan instead of continuing.
    planner_tools = [
        t for t in TOOL_DEFINITIONS
        if t.get("function", {}).get("name") != "ask_user"
    ]

    # Limit per-step rounds — keep steps focused and efficient
    step_max_rounds = min(max_rounds, 8)
    nudges = 0

    for round_num in range(step_max_rounds):
        logger.info(
            "  Step %s round %d/%d",
            step.step_id, round_num + 1, step_max_rounds,
        )

        try:
            result = create_chat_completion(
                provider_config=provider_config,
                provider=provider,
                messages=llm_messages,
                tools=planner_tools,
            )
        except Exception as ex:
            logger.error("LLM error in step %s round %d: %s", step.step_id, round_num + 1, ex)
            yield {"event": "_step_error", "data": {"error": str(ex)}}
            return

        assistant_message = result["message"]
        finish_reason = result["finish_reason"]
        tool_calls = assistant_message.get("tool_calls")

        if tool_calls and finish_reason in ("tool_calls", "stop"):
            llm_messages.append(assistant_message)

            last_result_summary = ""
            last_context_snippet = ""
            step_chart_ids: list[int] = getattr(step, "_chart_ids", [])

            for tool_call in tool_calls:
                func = tool_call["function"]
                tool_name = func["name"]
                try:
                    tool_args = json.loads(func["arguments"])
                except json.JSONDecodeError:
                    tool_args = {}

                logger.info(
                    "  Tool call: %s(%s)",
                    tool_name,
                    json.dumps(tool_args, default=str)[:200],
                )

                tool_result = execute_tool(
                    tool_name=tool_name,
                    arguments=tool_args,
                    database_id=database_id,
                    schema_name=schema_name,
                    catalog=catalog,
                    max_sample_rows=max_sample_rows,
                )

                summary = _summarize_result(tool_result)
                last_result_summary = summary

                # Track chart_ids for dashboard safety net
                if tool_result.get("chart_id"):
                    step_chart_ids.append(tool_result["chart_id"])
                    step._chart_ids = step_chart_ids  # type: ignore[attr-defined]

                # Validate chart data: run the SQL and check row count
                if tool_result.get("chart_id") and tool_args.get("sql"):
                    validation = _validate_chart_sql(
                        tool_args["sql"], database_id, schema_name, catalog,
                    )
                    if validation:
                        # Inject validation result into LLM context
                        tool_result["_data_validation"] = validation
                        logger.info(
                            "  Chart validation for chart %d: %s",
                            tool_result["chart_id"], validation,
                        )
                        yield {
                            "event": "step",
                            "data": {
                                "type": "tool_call",
                                "tool": "validate_data",
                                "args": {"chart_id": tool_result["chart_id"]},
                                "result_summary": validation,
                            },
                        }

                # Track if a dashboard was created
                if tool_result.get("dashboard_id"):
                    step._dashboard_created = True  # type: ignore[attr-defined]

                # Keep a compact snippet for the checker. Include the SQL that
                # actually ran — the executor often rewrites the planned query —
                # so the checker can judge aggregate semantics, not just row counts.
                # Progress, questions and editor placement without a preview
                # carry no data; keep the last real result instead.
                is_receipt = tool_name in ("set_editor_sql", "open_sql_tab") and "preview" not in tool_result
                if tool_name not in ("update_todo", "ask_user") and not is_receipt:
                    snippet = json.dumps(tool_result, default=str)[:500]
                    executed_sql = tool_args.get("sql")
                    if isinstance(executed_sql, str) and executed_sql.strip():
                        snippet = f"Executed SQL: {executed_sql[:1500]}\nResult: {snippet}"
                    last_context_snippet = snippet
                if tool_name in ("set_editor_sql", "open_sql_tab") and "error" not in tool_result:
                    step._editor_sql = tool_args.get("sql")  # type: ignore[attr-defined]

                # Yield step event
                yield {
                    "event": "step",
                    "data": {
                        "type": "tool_call",
                        "tool": tool_name,
                        "args": tool_args,
                        "result_summary": summary,
                    },
                }

                # Yield action events
                if tool_name in TOOLS_WITH_ACTIONS and "error" not in tool_result:
                    if "action" in tool_result:
                        action_data = {**tool_result}
                        action_data["type"] = action_data.pop("action")
                        yield {"event": "action", "data": action_data}
                    else:
                        yield {
                            "event": "action",
                            "data": {"type": tool_name, **tool_args},
                        }

                tool_result_str = json.dumps(tool_result, default=str)
                llm_messages.append({
                    "role": "tool",
                    "tool_call_id": tool_call["id"],
                    "content": tool_result_str,
                })

            # Update step context after each tool round
            step.result_summary = last_result_summary
            # A round of progress updates only must not erase the data an
            # earlier round of this step produced.
            if last_context_snippet:
                step.context_snippet = last_context_snippet

            continue

        # No tool calls. Some models (open-weight ones especially) announce the
        # next action ("I'll run the query...") and stop. Hold them to it a
        # couple of times before taking the text as the step's result.
        final_content = assistant_message.get("content", "") or ""
        if (
            _ANNOUNCES_ACTION.search(final_content[:300])
            and nudges < 2
            and round_num + 1 < step_max_rounds
        ):
            nudges += 1
            llm_messages.append({"role": "assistant", "content": final_content})
            llm_messages.append({
                "role": "user",
                "content": (
                    "Do it now: call the tool. Do not describe what you are going "
                    "to do; if the step is already complete, reply with its result."
                ),
            })
            continue

        # Step is done, LLM returned a text summary
        step.result_summary = final_content[:300] if final_content else step.result_summary
        yield {
            "event": "_step_done",
            "data": {"summary": final_content, "result_summary": step.result_summary},
        }
        return

    # Per-step round limit hit
    step.result_summary = step.result_summary or "Step completed (max rounds reached)"
    yield {
        "event": "_step_done",
        "data": {"summary": step.result_summary, "result_summary": step.result_summary},
    }


def _run_planner_stream(
    messages: list[dict[str, Any]],
    database_id: int,
    database_name: str | None = None,
    schema_name: str | None = None,
    catalog: str | None = None,
    current_sql: str | None = None,
    model_override: str | None = None,
    provider_override: str | None = None,
    plan_state: dict[str, Any] | None = None,
) -> Any:
    """Phased planner-driven streaming agent.

    Implements: DISCOVER → PLAN → EXECUTE → DELIVER → SUMMARIZE.

    If ``plan_state`` is provided, resumes the plan from where it left off
    (e.g. after an ask_user interruption).
    """
    config = get_ai_config()
    provider = provider_override or config["provider"]
    provider_config = get_provider_config(provider)
    if model_override:
        provider_config = {**provider_config, "model": model_override}

    max_rounds = config.get("max_tool_rounds", 10)
    max_sample_rows = config.get("max_sample_rows", 20)
    max_steps = config.get("planner_max_steps", 15)
    max_retries = config.get("planner_max_retries_per_step", 3)

    db_engine_type = _detect_db_engine_type(database_id)

    base_system_prompt = build_system_prompt(
        database_name=database_name,
        schema_name=schema_name,
        current_sql=current_sql,
        extra_prompt=config.get("system_prompt_extra", ""),
        db_engine_type=db_engine_type,
        system_prompt_override=config.get("system_prompt_override", ""),
    )

    # Extract the user's latest question from conversation history
    user_question = ""
    for msg in reversed(messages):
        if msg.get("role") == "user":
            user_question = msg.get("content", "")
            break

    if not user_question:
        yield {"event": "error", "data": {"error": "No user question found"}}
        return

    total_usage = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}

    # -----------------------------------------------------------------------
    # Try to resume an existing plan
    # -----------------------------------------------------------------------
    plan: ExecutionPlan | None = None
    if plan_state:
        try:
            plan = deserialize_plan(plan_state)
            # Inject the user's latest answer into context
            plan.context.user_answers[f"answer_{len(plan.context.user_answers)}"] = user_question
            logger.info(
                "Planner: RESUMED plan (phase=%s, step_idx=%d, %d steps)",
                plan.phase, plan.current_step_idx, len(plan.steps),
            )
        except Exception as ex:
            logger.warning("Planner: failed to deserialize plan_state: %s", ex)
            plan = None

    # -----------------------------------------------------------------------
    # Phase 1: DISCOVER (code-driven, no LLM)
    # -----------------------------------------------------------------------
    if plan is None:
        logger.info("Planner: DISCOVER phase for: %s", user_question[:200])
        yield {
            "event": "step",
            "data": {
                "type": "tool_call",
                "tool": "discover_schema",
                "args": {"question": user_question[:100]},
                "result_summary": "Exploring database schema...",
            },
        }

        discovery = discover_schema(
            database_id=database_id,
            schema_name=schema_name,
            catalog=catalog,
            user_question=user_question,
        )

        plan_context = PlanContext(
            tables=discovery.get("tables", {}),
            views=discovery.get("views", {}),
            entity_filter=discovery.get("entity_filter"),
            entity_name=discovery.get("entity_name"),
            db_backend=discovery.get("db_backend", ""),
            schema_name=schema_name,
            sample_values=discovery.get("sample_values", {}),
            entity_candidates=discovery.get("entity_candidates", []),
        )

        yield {
            "event": "step",
            "data": {
                "type": "tool_call",
                "tool": "discover_schema",
                "args": {},
                "result_summary": (
                    f"Discovered {len(plan_context.tables)} tables, "
                    f"{len(plan_context.views)} views"
                    + (f", entity: {plan_context.entity_name}" if plan_context.entity_name else "")
                    + (f", filter: {plan_context.entity_filter}" if plan_context.entity_filter else "")
                    + (f", {len(plan_context.entity_candidates)} candidates found"
                       if plan_context.entity_candidates else "")
                ),
            },
        }

        # If entity was extracted but not found, and we have candidates → ask_user
        if not plan_context.entity_filter and plan_context.entity_candidates:
            logger.info(
                "Planner: entity not found, asking user to pick from %d candidates",
                len(plan_context.entity_candidates),
            )
            extracted = discovery.get("_extracted_entity", "")
            options = [
                {"id": str(i), "label": c["name"]}
                for i, c in enumerate(plan_context.entity_candidates[:6])
            ]
            options.append({"id": "none", "label": "Egyik sem / None of these"})

            # Create a partial plan with phase=ask_user so we can resume
            partial_plan = ExecutionPlan(
                question=user_question,
                context=plan_context,
                phase="ask_user",
            )
            plan_state_for_resume = serialize_plan(partial_plan)

            yield {
                "event": "action",
                "data": {
                    "type": "ask_user",
                    "question": (
                        f"Several matches for \"{extracted}\" — which one do you mean? / "
                        f"Több találat is van \"{extracted}\" keresésre — melyikre gondoltál?"
                    ),
                    "options": options,
                },
            }
            # End the stream — frontend will resume with user's answer + plan_state
            yield {
                "event": "response",
                "data": {
                    "response": (
                        "Please pick the one you mean from the list. / "
                        "Kérlek, válaszd ki a listából, melyikre gondoltál."
                    ),
                    "usage": total_usage,
                    "plan_state": plan_state_for_resume,
                },
            }
            return

        # -----------------------------------------------------------------------
        # Phase 2: PLAN (one LLM call with rich context)
        # -----------------------------------------------------------------------
        logger.info("Planner: PLAN phase")
        yield {
            "event": "step",
            "data": {
                "type": "tool_call",
                "tool": "create_plan",
                "args": {"question": user_question[:100]},
                "result_summary": "Creating execution plan with discovered context...",
            },
        }

        try:
            plan = create_plan(
                question=user_question,
                plan_context=plan_context,
                provider_config=provider_config,
                provider=provider,
                max_steps=max_steps,
            )
        except Exception as ex:
            logger.error("Planner failed to create plan: %s", ex)
            yield {
                "event": "step",
                "data": {
                    "type": "tool_call",
                    "tool": "create_plan",
                    "args": {},
                    "result_summary": f"Plan creation failed: {ex} — falling back to simple mode",
                },
            }
            yield from _run_simple_stream(
                messages, database_id, database_name, schema_name,
                catalog, current_sql, model_override, provider_override,
            )
            return

        logger.info("Planner: plan created with %d steps", len(plan.steps))
        yield {
            "event": "step",
            "data": {
                "type": "tool_call",
                "tool": "create_plan",
                "args": {"question": user_question[:100]},
                "result_summary": f"Plan created: {len(plan.steps)} steps",
            },
        }

    # -----------------------------------------------------------------------
    # Resume from ask_user (entity selection)
    # -----------------------------------------------------------------------
    if plan and plan.phase == "ask_user":
        logger.info("Planner: resuming from ask_user, user answered: %s", user_question[:100])
        selected_entity = user_question.strip()

        if selected_entity.lower() not in ("egyik sem", "none of these", "egyik sem / none of these"):
            # User selected a candidate — do the entity lookup with the exact name
            is_mssql = "mssql" in plan.context.db_backend
            from ai_assistant.tools import _lookup_entity, _sample_entity_data

            entity_filter = _lookup_entity(
                database_id,
                plan.context.schema_name or ("dbo" if is_mssql else "public"),
                catalog,
                selected_entity,
                plan.context.tables,
                is_mssql,
            )
            if entity_filter:
                plan.context.entity_filter = entity_filter
                plan.context.entity_name = selected_entity
                plan.context.entity_candidates = []

                # Sample entity data now that we have a filter
                sample_info = _sample_entity_data(
                    database_id,
                    plan.context.schema_name or ("dbo" if is_mssql else "public"),
                    catalog,
                    entity_filter,
                    plan.context.tables,
                    is_mssql,
                )
                if sample_info:
                    plan.context.sample_values = sample_info

                logger.info(
                    "Planner: entity '%s' resolved with filter: %s",
                    selected_entity, entity_filter[:100],
                )
                yield {
                    "event": "step",
                    "data": {
                        "type": "tool_call",
                        "tool": "discover_schema",
                        "args": {},
                        "result_summary": f"Entity resolved: {selected_entity}",
                    },
                }
            else:
                logger.warning(
                    "Planner: selected entity '%s' lookup failed — proceeding without filter",
                    selected_entity,
                )
        else:
            logger.info("Planner: user selected 'none' — proceeding without entity filter")

        # Now create the plan
        plan.phase = "plan"
        logger.info("Planner: PLAN phase (after entity selection)")
        yield {
            "event": "step",
            "data": {
                "type": "tool_call",
                "tool": "create_plan",
                "args": {"question": plan.question[:100]},
                "result_summary": "Creating execution plan...",
            },
        }
        try:
            plan = create_plan(
                question=plan.question,
                plan_context=plan.context,
                provider_config=provider_config,
                provider=provider,
                max_steps=max_steps,
            )
        except Exception as ex:
            logger.error("Planner failed to create plan after entity selection: %s", ex)
            yield {
                "event": "error",
                "data": {"error": f"Plan creation failed: {ex}"},
            }
            return

        logger.info("Planner: plan created with %d steps", len(plan.steps))
        yield {
            "event": "step",
            "data": {
                "type": "tool_call",
                "tool": "create_plan",
                "args": {"question": plan.question[:100]},
                "result_summary": f"Plan created: {len(plan.steps)} steps",
            },
        }

    # Emit plan as update_todo
    yield {
        "event": "action",
        "data": {"type": "update_todo", "items": plan_to_todo_items(plan)},
    }

    # -----------------------------------------------------------------------
    # Phase 3: EXECUTE steps
    # -----------------------------------------------------------------------
    plan.phase = "execute"
    step_idx = plan.current_step_idx

    while step_idx < len(plan.steps):
        step = plan.steps[step_idx]

        if step.status == "done":
            step_idx += 1
            continue

        step.status = "in_progress"
        yield {
            "event": "action",
            "data": {"type": "update_todo", "items": plan_to_todo_items(plan)},
        }

        logger.info(
            "Planner: executing step %s/%d: %s",
            step.step_id, len(plan.steps), step.description,
        )

        step_system_prompt = _build_step_system_prompt(
            base_system_prompt, step, plan.context,
        )

        step_error = None
        step_summary = ""

        for evt in _run_step_tools(
            step=step,
            system_prompt=step_system_prompt,
            user_question=user_question,
            provider_config=provider_config,
            provider=provider,
            database_id=database_id,
            schema_name=schema_name,
            catalog=catalog,
            max_sample_rows=max_sample_rows,
            max_rounds=max_rounds,
        ):
            if evt["event"] == "_step_done":
                step_summary = evt["data"].get("summary", "")
                break
            elif evt["event"] == "_step_error":
                step_error = evt["data"].get("error", "Unknown error")
                break
            else:
                yield evt

        if step_error:
            step.status = "error"
            step.error = step_error
            step.retry_count += 1

            if step.retry_count < max_retries:
                logger.info(
                    "Planner: step %s failed (attempt %d/%d), will retry",
                    step.step_id, step.retry_count, max_retries,
                )
                step.status = "pending"
                yield {
                    "event": "action",
                    "data": {"type": "update_todo", "items": plan_to_todo_items(plan)},
                }
                continue
            else:
                logger.warning(
                    "Planner: step %s failed after %d retries",
                    step.step_id, max_retries,
                )
                yield {
                    "event": "action",
                    "data": {"type": "update_todo", "items": plan_to_todo_items(plan)},
                }
                step_idx += 1
                continue

        # Step succeeded — update context
        step.status = "done"
        step.result_summary = step_summary[:300] if step_summary else step.result_summary

        # Update PlanContext with step results. The final summary is written
        # from these alone, so they carry the SQL and data, not just the
        # executor's closing remark.
        step_record = step.result_summary or "(no summary)"
        if step.context_snippet:
            step_record += f"\n  Last query and result: {step.context_snippet}"
        if getattr(step, "_editor_sql", None):
            step_record += f"\n  SQL placed in the editor: {step._editor_sql[:1500]}"  # type: ignore[attr-defined]
        plan.context.step_results[str(step.step_id)] = step_record

        # Collect chart IDs from step
        for cid in getattr(step, "_chart_ids", []):
            if cid not in plan.context.chart_ids:
                plan.context.chart_ids.append(cid)

        # Track dashboard creation
        if getattr(step, "_dashboard_created", False):
            plan.context.dashboard_created = True
            logger.info(
                "Planner: dashboard_created flag set to True after step %s",
                step.step_id,
            )

        yield {
            "event": "action",
            "data": {"type": "update_todo", "items": plan_to_todo_items(plan)},
        }

        # Check & replan
        try:
            updates = check_step_result(
                plan=plan,
                current_step=step,
                provider_config=provider_config,
                provider=provider,
            )
            if updates:
                logger.info(
                    "Planner: checker returned %d updates after step %s",
                    len(updates), step.step_id,
                )
                apply_plan_updates(plan, step_idx, updates, max_steps=max_steps)
                yield {
                    "event": "action",
                    "data": {"type": "update_todo", "items": plan_to_todo_items(plan)},
                }
        except Exception as ex:
            logger.warning("Planner: checker failed for step %s: %s", step.step_id, ex)

        step_idx += 1

    # -----------------------------------------------------------------------
    # Phase 4: DELIVER — Dashboard safety net
    # -----------------------------------------------------------------------
    plan.phase = "deliver"
    dashboard_keywords = any(
        kw in user_question.lower()
        for kw in ("dashboard", "dashboardot", "műszerfal", "irányítópult")
    )

    # Double-check: scan step results for dashboard creation signals
    if not plan.context.dashboard_created:
        for summary in plan.context.step_results.values():
            if "dashboard" in summary.lower() and (
                "created" in summary.lower() or "dashboard_id" in summary.lower()
                or "/superset/dashboard/" in summary
            ):
                logger.info(
                    "Planner: dashboard_created detected from step result: %s",
                    summary[:200],
                )
                plan.context.dashboard_created = True
                break

    if dashboard_keywords and not plan.context.dashboard_created:
        chart_ids = plan.context.chart_ids
        # Fallback: parse from step results
        if not chart_ids:
            for summary in plan.context.step_results.values():
                for match in re.findall(r"chart_id[\"']?\s*[:=]\s*(\d+)", summary):
                    cid = int(match)
                    if cid not in chart_ids:
                        chart_ids.append(cid)

        if chart_ids:
            logger.info(
                "Planner: dashboard safety net — creating dashboard with chart IDs: %s",
                chart_ids,
            )
            from ai_assistant.tools import tool_create_dashboard
            dash_result = tool_create_dashboard(
                chart_ids=chart_ids,
                dashboard_title=user_question[:80],
            )
            dash_summary = _summarize_result(dash_result)
            plan.context.step_results["deliver"] = dash_summary
            if dash_result.get("dashboard_id"):
                plan.context.dashboard_created = True

            if "error" not in dash_result and "action" in dash_result:
                action_data = {**dash_result}
                action_data["type"] = action_data.pop("action")
                yield {"event": "action", "data": action_data}
            yield {
                "event": "step",
                "data": {
                    "type": "tool_call",
                    "tool": "create_dashboard",
                    "args": {"chart_ids": chart_ids},
                    "result_summary": dash_summary,
                },
            }
        else:
            logger.warning("Planner: DELIVER — no chart IDs found for dashboard")
    else:
        logger.info(
            "Planner: DELIVER — dashboard already created=%s, keywords=%s",
            plan.context.dashboard_created, dashboard_keywords,
        )

    # -----------------------------------------------------------------------
    # Phase 5: SUMMARIZE
    # -----------------------------------------------------------------------
    plan.phase = "done"
    logger.info("Planner: all steps done, generating summary")

    summary_parts = [f"Original question: {user_question}\n\nExecution results:"]
    for sid, summary in plan.context.step_results.items():
        summary_parts.append(f"- Step {sid}: {summary}")
    # Steps that did not finish still ran queries; their last result may be
    # exactly the answer, so the summary must see it, marked as such.
    for s in plan.steps:
        if str(s.step_id) in plan.context.step_results:
            continue
        record = f"- Step {s.step_id} ({s.status}): {s.description}"
        if s.context_snippet:
            record += f"\n  Last query and result: {s.context_snippet}"
        if getattr(s, "_editor_sql", None):
            record += f"\n  SQL placed in the editor: {s._editor_sql[:1500]}"  # type: ignore[attr-defined]
        summary_parts.append(record)

    # Mark all todos done
    for s in plan.steps:
        if s.status != "error":
            s.status = "done"
    yield {
        "event": "action",
        "data": {"type": "update_todo", "items": plan_to_todo_items(plan)},
    }

    # Ask LLM for a coherent final response
    summary_messages: list[dict[str, Any]] = [
        {"role": "system", "content": base_system_prompt},
        {"role": "user", "content": (
            "You have completed a multi-step task. Here is what was accomplished:\n\n"
            + "\n".join(summary_parts)
            + "\n\nProvide a clear, complete summary for the user. "
            "Include key findings, any SQL queries that were set in the editor, "
            "and any charts that were created. "
            "For every total, count or average you report, state in one line the "
            "assumptions behind it — the grain (one row per what), which row was "
            "treated as authoritative where several exist (e.g. latest by revision), "
            "and the filters applied — so the user can catch a wrong business rule. "
            "If a dashboard was created, include its direct link as a Markdown link "
            "so the user can click it (e.g. [Dashboard title](/superset/dashboard/ID/))."
        )},
    ]

    try:
        final_result = create_chat_completion(
            provider_config=provider_config,
            provider=provider,
            messages=summary_messages,
            tools=None,
        )
        final_content = final_result.get("message", {}).get("content", "")
        usage = final_result.get("usage", {})
        total_usage["prompt_tokens"] += usage.get("prompt_tokens", 0)
        total_usage["completion_tokens"] += usage.get("completion_tokens", 0)
        total_usage["total_tokens"] += usage.get("total_tokens", 0)
    except Exception:
        final_content = "\n".join(summary_parts)

    # Serialize plan state for frontend persistence
    final_plan_state = serialize_plan(plan)

    yield {
        "event": "response",
        "data": {
            "response": final_content or "Task completed.",
            "usage": total_usage,
            "plan_state": final_plan_state,
        },
    }


def _summarize_result(result: dict[str, Any]) -> str:
    """Create a short summary of a tool result for display in the UI."""
    if "error" in result:
        return f"Error: {result['error'][:100]}"

    if "schemas" in result:
        schemas = result["schemas"]
        return f"Found {len(schemas)} schemas: {', '.join(schemas[:5])}{'...' if len(schemas) > 5 else ''}"

    if "tables" in result:
        tables = result["tables"]
        return f"Found {len(tables)} tables in {result.get('schema', '?')}"

    if "views" in result:
        views = result["views"]
        return f"Found {len(views)} views in {result.get('schema', '?')}"

    if "columns" in result and "table" in result:
        cols = result["columns"]
        return f"Table {result.get('table', '?')}: {len(cols)} columns"

    if "datasets" in result:
        return f"Found {result.get('count', '?')} datasets"

    if "charts" in result:
        return f"Found {result.get('count', '?')} charts"

    # Single dataset detail
    if "name" in result and "columns" in result and "metrics" in result:
        return f"Dataset '{result['name']}': {len(result['columns'])} columns, {len(result['metrics'])} metrics"

    # Single chart detail
    if "name" in result and "viz_type" in result and "params" in result:
        return f"Chart '{result['name']}' ({result['viz_type']})"

    # Update results (dataset or chart)
    if "changes" in result and "message" in result:
        return f"{result['message']}: {len(result['changes'])} change(s)"

    if "dashboard_url" in result:
        return f"Dashboard created: {result.get('dashboard_title', '?')} — URL: {result['dashboard_url']}"

    if "data" in result:
        return f"{result.get('row_count', '?')} rows returned"

    if "values" in result:
        vals = result["values"]
        return f"{len(vals)} distinct values in {result.get('column', '?')}"

    if "action" in result:
        if result["action"] == "open_chart":
            saved = "saved" if result.get("saved") else "preview"
            return f"Chart created ({saved}): {result.get('chart_name', '?')}"
        if result["action"] == "ask_user":
            return f"Question: {result.get('question', '?')[:80]}"
        if result["action"] == "update_todo":
            items = result.get("items", [])
            done = sum(1 for i in items if i.get("status") == "done")
            return f"Todo: {done}/{len(items)} items done"
        return f"Frontend action: {result['action']}"

    return json.dumps(result, default=str)[:100]
