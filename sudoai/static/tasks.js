for (const form of document.querySelectorAll('.task-edit')) {
  form.addEventListener('submit', async event => {
    event.preventDefault();
    const button = form.querySelector('button');
    const status = form.querySelector('.task-status');
    button.disabled = true;
    try {
      const data = Object.fromEntries(new FormData(form));
      const response = await fetch(`/api/v1/sessions/${encodeURIComponent(form.dataset.session)}/tasks/${encodeURIComponent(form.dataset.task)}/edit`, {
        method: 'PUT', headers: {'Content-Type': 'application/json', 'X-SudoAI-CSRF': document.querySelector('meta[name="sudoai-csrf"]').content}, body: JSON.stringify(data)
      });
      if (!response.ok) throw new Error('Could not save this edit. Check the text and try again.');
      location.reload();
    } catch (error) { status.textContent = error.message; }
    finally { button.disabled = false; }
  });
}
for (const link of document.querySelectorAll('.task-export')) {
  link.addEventListener('click', () => {
    link.closest('details').querySelector('.task-export-status').textContent = 'Draft requested. SudoAI cannot confirm whether Todoist opened or the task was added. If nothing opens, install Todoist or copy the task text manually.';
  });
}
