import { app } from '../../../scripts/app.js';
import { api } from '../../../scripts/api.js';

app.registerExtension({
    name: 'PersistentQueue.Canvas',
    getCanvasMenuItems() {
        return [{content: 'Restart ComfyUI', callback: async () => {
            try {
                const response = await api.fetchApi('/queue');
                if (!response.ok) throw new Error('Could not check the queue.');
                const queue = await response.json();
                if (queue.queue_running?.length || queue.queue_pending?.length) {
                    window.alert('The queue is active. Wait for jobs to finish before restarting.');
                    return;
                }
                if (!window.confirm('Restart the ComfyUI server? Save your canvas changes first.')) return;
                const restart = await api.fetchApi('/api/pqueue/restart', {method:'POST', headers:{'Content-Type':'application/json'}, body:'{}'});
                if (!restart.ok) throw new Error(`Restart returned HTTP ${restart.status}.`);
            } catch (error) {
                window.alert(`Could not restart ComfyUI: ${error.message}`);
            }
        }}];
    }
});
