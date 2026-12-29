"""Ask a configured competition model to create a first draft and one correction."""

from time import sleep

from core.models import MAPError
from evolution.validator import validate
from evolution.workflow import BackendUnavailable, EvolutionError, clone, identifier, require


_SYSTEM = """Produce one complete JSON object for an audited event workflow. No surrounding prose.
owner_task is the paired owner's original goal. inventory lists only usable platform tools and
events. installed lists registered skills. Identify the data, effects and computation the task
requires. Reuse a fitting skill with {"reuse":ID}. Compose available capabilities at level 2.
When a necessary pure data transformation is absent, implement it at level 3, even if it needs
no tool calls. The ability to run a workflow or access its input is already provided. Return
{"blocked":STRING} only when essential task facts or permissions are missing.

RESPONSE CONTRACT. The type notation below is a schema, not the answer.
Object keys in braces are required unless marked optional. No extra keys.
ID means /^[a-z][a-z0-9_]{0,47}$/; JSON means any JSON value; STRING is a JSON string.
A level 2 candidate has exactly:
  {name:ID, level:2, description:STRING, workflow:Workflow, tests:[WorkflowTest,...]}
A level 3 candidate has exactly:
  {name:ID, level:3, description:STRING, workflow:Workflow, tests:[WorkflowTest,...],
   gap:{capability:ID,reason:STRING}, source:STRING, transform_tests:[TransformTest,...]}
The gap names the missing computation and explains why existing tools cannot supply it.

Workflow = {events:[ID,...], steps:[Step,...], result:Expression}.
Use an empty events array for explicit invocation; otherwise select catalog event IDs.
Expression is a JSON literal, array or object whose nested values can include a reference object
{"$ref":Path}. Path is ["input" or "state" or "vars", STRING or array index, ...].
All references must resolve when evaluated. Tool and transform save values under vars; set saves
under state. There are exactly four allowed step shapes:
  {op:"tool",name:ID,args:Expression,save:ID}
  {op:"transform",args:Expression,save:ID}
  {op:"set",key:ID,value:Expression}
  {op:"if",when:Condition,then:[Step,...], optional else:[Step,...]}
A tool reply is {status:STRING,value:JSON,reason:STRING or null}. A transform saves its raw JSON
value, with no status wrapper. A Condition has exactly one operator key. eq/gt/gte/lt/lte take
two expressions as an array; exists takes a Path; not takes one Condition; and/or take arrays of
Conditions. Ordered comparisons take numbers. Construct a result from the requested output.
Workflows may only call catalog tool names. Use transform only in level 3, and call it in that
workflow so the required input reaches that code and the computation contributes to its result.

WorkflowTest = {input:JSON,expected:JSON, optional state:object, optional next_state:object,
                optional calls:[{name:ID,args:JSON,reply:{status:STRING,value:JSON,reason:STRING or null}},...]}.
Include at least one workflow test. For subscribed workflows include the event kind in its
input object. expected is the exact workflow result, not an action receipt or state wrapper.
state defaults to {}; next_state defaults to the supplied state. calls lists every actual tool
call in execution order with exact arguments and the simulated reply. Use no live tools in tests.
TransformTest = {input:JSON,expected:JSON}. Include at least two distinct transform inputs and
expected raw outputs. At least one workflow test must execute the transform step.

source is one JSON string with escaped newlines carrying a complete def transform(data): ...
body. Use literals, assignments, if, return, explicit bounded for, indexing, slicing and positional
calls to allowed helpers such as len, enumerate, range, sorted, sum, min, max, str, int, float, bool;
dict.get/items/keys/values and list.append are allowed. No imports, while, comprehensions,
f-strings, I/O or arbitrary attributes. Pass all data through args and return a JSON value.
Never invent a recipient, retention policy, hardware primitive or approval.

Return the fully populated object, including code and all relevant workflow and test fields.
Check keys, types and references before sending. If correction is provided, replace the previous
draft with a complete standalone object and address the reported defect. Never return only the
changed field or a partial patch. Do not quote this schema in your response.
"""


def generate(client, model, task, catalog, allowed, installed):
    inventory = catalog.inventory(allowed)
    can_reuse = {
        skill["name"] for skill in installed if set(skill["capabilities"]) <= allowed
    }
    attempts = []
    request = {"owner_task": task, "inventory": inventory, "installed": installed}
    for attempt in range(2):
        record = {"attempt": attempt + 1}
        attempts.append(record)
        try:
            response = clone(client.complete_json(_SYSTEM, request, model=model))
            record["response"] = response
            require(type(response) is dict, "model must return one object")
            if response.keys() == {"reuse"}:
                name = identifier(response["reuse"])
                require(name in can_reuse, "reuse requires a permitted installed skill")
                return "reuse", name, None, attempts
            if response.keys() == {"blocked"}:
                reason = response["blocked"]
                require(type(reason) is str and 0 < len(reason) <= 500, "invalid blocked response")
                record["error"] = reason
                return "blocked", None, None, attempts
            _, capabilities, checked = validate(response, catalog, allowed, installed)
            record["checked"] = checked
            return "validated", response, capabilities, attempts
        except BackendUnavailable as error:
            record["error"] = str(error)
            break
        except (EvolutionError, MAPError) as error:
            record["error"] = str(error)[:240]
            if isinstance(error, MAPError):
                if error.detail is not None:
                    record["error"] += ": " + error.detail
                if error.kind != "response_format":
                    break
            if attempt == 0:
                sleep(0.3)
                request = {
                    **request,
                    "correction": {
                        "error": record["error"],
                        "draft": record.get("response"),
                        "instruction": "Return the complete corrected object with all required fields.",
                    },
                }
    return "failed", None, None, attempts
