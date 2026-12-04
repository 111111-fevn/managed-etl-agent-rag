"""Bounded, explicit discussion projection shared by generation and repair."""


def conversation_history(state):
    result = []
    for item in state.get('conversation_history', [])[-16:]:
        if not isinstance(item, dict) or not isinstance(item.get('questions'), list):
            continue
        questions = [question[:500] for question in item['questions'][:8] if isinstance(question, str)]
        answer = item.get('answer')
        if questions and (answer is None or isinstance(answer, str)):
            result.append({'questions': questions, 'answer': answer[:2000] if answer is not None else None})
    return result


def record_questions(state, questions):
    return conversation_history({'conversation_history': [*conversation_history(state),
        {'questions': questions, 'answer': None}]})


def record_answer(state, answer):
    history = conversation_history(state)
    if not history or history[-1]['answer'] is not None:
        # Upgrade a pre-history checkpoint using its persisted current questions.
        history = record_questions(state, state.get('questions', []))
    if history:
        history[-1]['answer'] = answer[:2000]
    return history
