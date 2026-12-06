.. _tracing:

===============
Orkes Tracer
===============

The Orkes tracer is a powerful tool for debugging and understanding your workflows. It automatically captures detailed information about the execution of your graph, including the inputs and outputs of each node, and any LLM calls made within them.

This detailed, step-by-step record of your graph's execution is invaluable for debugging complex logic, optimizing performance, and gaining a clear understanding of how your state changes over time.

How to Use the Tracer
=====================

Tracing is enabled by default when you run an Orkes graph. The primary way to interact with the tracer is by visualizing its output.

``orkes_tracable``
------------------

The ``orkes_tracable`` is a decorator that you can apply to your Python functions to make them compatible with the Orkes graph. While it's not strictly for tracing, any function wrapped with it will have its execution (inputs, outputs, and any errors) automatically captured in the trace when it's run as part of a graph.

Here is a simple example of how to use it:

.. code-block:: python

   from orkes.graph import orkes_tracable

   @orkes_tracable
   def my_function(input_1: str, input_2: int) -> dict:
       """
       A simple function that processes inputs and returns a dictionary.
       """
       # Your function logic here
       result = {
           "output_1": f"{input_1}_{input_2}",
           "output_2": input_2 * 2
       }
       return result

When this function is used as a node in an Orkes graph, the tracer will automatically record the values of ``input_1`` and ``input_2``, as well as the dictionary that the function returns (if you use it in the graph). This allows you to inspect the exact inputs and outputs of each function in your graph, which is essential for debugging.

LLM Traces
----------

A key feature of the Orkes tracer is its automatic capturing of LLM interactions. When you make a call to an LLM service from within a node in your graph, the tracer will automatically record:

- The exact prompt sent to the LLM.
- The raw response received from the LLM.
- Any tool calls requested by the LLM.
- The final message returned by the LLM.

This makes it easy to debug agentic behavior and understand why your LLM is making certain decisions.

Each call is numbered within the run (``call_number``), and its record is a
copy of what was sent at that moment, so appending to the same conversation
later doesn't change earlier records.

How much of each call's messages is kept is set on the client with
``trace_messages``, or per call:

.. code-block:: python

   client = LLMFactory.create_anthropic(api_key, trace_messages="new")   # the default
   client.send_message(messages, trace_messages="full")                  # this call only

- ``"new"`` (default): only the messages added since an earlier call whose
  messages this call starts with, as ``{"messages": [...], "from_call": n,
  "keep": k}``. A conversation that grows call by call is stored once
  instead of again with every call.
- ``"full"``: every message of every call, as ``{"messages": [...]}``.
- ``"none"``: only how many messages were sent, ``{"count": n}``, for
  prompts that shouldn't be stored. This covers the LLM call records only:
  a conversation you also keep in the graph state is still in the state's
  trace.

Tools that are the same as an earlier call's are recorded as
``{"same_as_call": n}``. To see everything a call was sent:

.. code-block:: python

   from orkes.graph import llm_messages_at

   messages = llm_messages_at(runner.trace, 3)   # call 3, every message, as dicts

What a Trace Records
--------------------

Each run gets a fresh trace with its own ``run_id``, even when you call
``run()`` many times on the same compiled graph.

**For the run** (``TracesSchema``):

- ``status``: ``RUNNING`` while the run is in progress, then ``FINISHED``,
  or ``FAILED`` if any node or gate raised.
- ``start_time`` and ``elapsed_time``.
- ``error``: for a failed run, ``"ExceptionType: message"`` followed by the
  traceback. Capped at 8 KB by dropping the oldest frames, so the line that
  raised is always kept.
- ``failed_node``: the node that raised. Inside parallel branches this is the
  node in the branch, not the node that split into branches.
- ``initial_state``: a copy of the state the run started with.
- ``final_state``: a copy of the state when the run ended: the run's output,
  or the state at the failure.

**For every edge traversal** (``EdgeTrace``):

- ``from_node`` and ``to_node`` (a list for a parallel split).
- ``started_at``: when the step started (Unix time, seconds).
- ``elapsed``: how long the whole step took.
- ``node_elapsed``: how long the node's own function took, without Orkes'
  bookkeeping. ``0.0`` for ``START``, which runs no function.
- ``state_update``: what the step changed in the state, as
  ``{"set": {...}, "append": {...}, "remove": [...]}`` with only the parts
  that apply. ``append`` holds items added to the end of a list, so a growing
  conversation records one message per step, not the whole history again.
  Changes made in place (``state["x"].append(...)``) are recorded too.
- ``meta["branch"]``: inside a parallel branch, the branch it ran in.
- ``passes_left``: how many more times this edge may be taken before
  ``max_passes`` stops the run.
- ``llm_traces`` and ``function_traces``: the LLM calls and
  ``@orkes_tracable`` functions made during this step only.
- ``error``: set on the step that failed, so the failing edge appears in the
  trace even though the run stopped there.

State at Any Step
-----------------

The trace stores the state once, then only what each step changed. To see
the state just before a step, replay it with ``state_at``:

.. code-block:: python

   from orkes.graph import state_at

   runner.run(state)
   before_third = state_at(runner.trace, 2)        # before edges_trace[2] ran
   end = state_at(runner.trace, len(runner.trace.edges_trace))   # == final_state

It works on a trace loaded from its JSON file too. For a step inside a
parallel branch it returns the branch's own state, and it includes changes
made to ``runner.graph_state`` while the run was paused.

Size Limits
-----------

One recorded value can still be huge: a tool that reads a 5 MB file, a
base64 image in the state, a prompt with whole documents pasted in. Each
value the trace records is limited to ``trace_limit`` bytes (256 KB by
default). A bigger one is recorded as a marker:

.. code-block:: python

   {"_truncated": True, "size": 5872025, "type": "str", "preview": "ERROR timeout\nERROR ..."}

Containers get ``"length"`` instead of ``"preview"``. A dict keeps the fields
that fit, so a message still shows its ``role`` with only its ``content``
cut. Lists are limited item by item.

The limit applies to what's recorded only: the state your nodes see and
what ``run()`` returns are never changed. It covers each value in the
initial and final state and in every step's changes, each LLM message and
tool schema, and each ``@orkes_tracable`` argument and return value. The
first truncation in a run logs one warning naming the node and key.

.. code-block:: python

   graph = OrkesGraph(State, trace_limit=1024 * 1024)   # 1 MB per value
   graph = OrkesGraph(State, trace_limit=None)          # record everything
   runner.trace_limit = None                            # from the next run

``orkes.graph.is_truncated(value)`` tells a marker from a real value.
``state_at()`` returns the marker in place of the value.

Saving and Sending Traces
-------------------------

- ``runner.save_run_trace()`` writes the trace as JSON to
  ``traces/trace_<run_id>.json``. Values JSON can't encode (``datetime``,
  custom objects) are written as text instead of failing.
- ``runner.visualize_trace()`` writes the interactive HTML view described
  below.
- **Trace sinks** receive the trace *while the run is happening*. Pass them
  as ``OrkesGraph(..., trace_sinks=[...])``. ``WatcherSink`` sends runs to
  Orkes Watcher, a web dashboard for live runs and run history; see
  :ref:`orkes_watcher`.

Turning Tracing Off
-------------------

``OrkesGraph(..., traced=False)`` skips all trace bookkeeping for the fastest
possible runs. Trace sinks need tracing, so ``trace_sinks`` can't be combined
with ``traced=False``.

Visualizing Traces
------------------

After running your graph, you can generate an interactive HTML file that visualizes the entire execution trace. This is the most powerful way to use the tracer.

To generate the visualization, use the ``visualize_trace`` method on the ``GraphRunner`` object after running your graph. ``compile()`` returns the ``GraphRunner`` directly -- there's no separate runner to construct:

.. code-block:: python

   from orkes.graph import OrkesGraph

   # ... (define your graph)

   graph = OrkesGraph(MyState)
   graph.add_node(...)
   # ... (add edges, then)
   runner = graph.compile()
   final_state = runner.run(initial_state)

   # Generate the trace file (written to the 'traces' folder by default)
   runner.visualize_trace()

This will create an HTML file that you can open in your browser.

.. image:: ../../../assets/inspector-example.png
   :alt: Inspector Snippets
   :width: 450px
   :align: center

The visualization shows:

- The complete graph structure.
- The exact path of execution through the graph.
- A detailed view of the state at the beginning and end of each step.
- A dedicated section for every LLM call, showing the prompts and responses.

Using the visualizer is the most efficient way to debug and understand your Orkes workflows.
