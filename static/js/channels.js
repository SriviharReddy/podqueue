import { API } from './api.js';

const channelsGrid = document.getElementById('channels-grid');
const addChannelBtn = document.getElementById('add-channel-btn');
const addChannelModal = document.getElementById('add-channel-modal');
const addChannelForm = document.getElementById('add-channel-form');

const editChannelModal = document.getElementById('edit-channel-modal');
const editChannelForm = document.getElementById('edit-channel-form');

const castriaSelect = document.getElementById('castria-show-select');
const loadCastriaBtn = document.getElementById('load-castria-btn');

const CASTRIA_EMPTY_OPTION = '<option value="">Press “Load” to fetch your Castria shows</option>';

function isCastriaUrl(url) {
    return typeof url === 'string' && url.toLowerCase().startsWith('castria:');
}

export function escapeHtml(value) {
    return String(value ?? '').replace(/[&<>"']/g, ch => ({
        '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
    }[ch]));
}

export function safeHttpUrl(url) {
    if (typeof url !== 'string') return '#';
    const trimmed = url.trim();
    if (/^https?:\/\//i.test(trimmed)) {
        return trimmed;
    }
    return '#';
}

function toFeedId(title) {
    // Must satisfy the backend's ^[a-zA-Z0-9_-]+$ pattern
    return String(title || '').replace(/[^a-zA-Z0-9]+/g, '').slice(0, 40);
}

function resetCastriaPicker() {
    if (!castriaSelect) return;
    castriaSelect.innerHTML = CASTRIA_EMPTY_OPTION;
    castriaSelect.disabled = true;
}

let channelsInitialized = false;
let editingSponsorblockValue = false;

export function initChannels() {
    if (channelsInitialized) return;
    channelsInitialized = true;

    addChannelBtn.addEventListener('click', () => {
        addChannelForm.reset();
        resetCastriaPicker();
        addChannelModal.classList.add('active');
    });

    if (loadCastriaBtn && castriaSelect) {
        loadCastriaBtn.addEventListener('click', async () => {
            const originalText = loadCastriaBtn.textContent;
            loadCastriaBtn.disabled = true;
            loadCastriaBtn.textContent = 'Loading…';
            try {
                const shows = await API.getCastriaSubscriptions();
                if (!shows.length) {
                    castriaSelect.innerHTML = '<option value="">No Castria shows found</option>';
                } else {
                    castriaSelect.innerHTML = '<option value="">Select a Castria show…</option>' +
                        shows.map(s => `<option value="${escapeHtml(s.id)}">${escapeHtml(s.title || s.id)}</option>`).join('');
                }
                castriaSelect.disabled = false;
            } catch (err) {
                resetCastriaPicker();
                alert(`Could not load Castria shows: ${err.message}`);
            } finally {
                loadCastriaBtn.disabled = false;
                loadCastriaBtn.textContent = originalText;
            }
        });

        castriaSelect.addEventListener('change', () => {
            if (!castriaSelect.value) return;
            document.getElementById('add-chan-url').value = `castria:${castriaSelect.value}`;
            const idField = document.getElementById('add-chan-id');
            if (!idField.value.trim()) {
                idField.value = toFeedId(castriaSelect.options[castriaSelect.selectedIndex].textContent);
            }
        });
    }
    
    addChannelForm.addEventListener('submit', async (e) => {
        e.preventDefault();
        const id = document.getElementById('add-chan-id').value.trim();
        const url = document.getElementById('add-chan-url').value.trim();
        const limit = parseInt(document.getElementById('add-chan-limit').value, 10);
        const sponsorblock = document.getElementById('add-chan-sponsorblock').checked;
        const interval = parseInt(document.getElementById('add-chan-interval').value, 10);
        
        try {
            await API.createChannel(id, url, limit, sponsorblock, interval);
            addChannelModal.classList.remove('active');
            loadChannelsList();
        } catch (err) {
            alert(`Error adding channel: ${err.message}`);
        }
    });
    
    editChannelForm.addEventListener('submit', async (e) => {
        e.preventDefault();
        const id = document.getElementById('edit-chan-id').value;
        const limit = parseInt(document.getElementById('edit-chan-limit').value, 10);
        const sponsorblockChecked = document.getElementById('edit-chan-sponsorblock').checked;
        // Preserve custom comma-separated SponsorBlock categories if still enabled.
        const sponsorblock = sponsorblockChecked
            ? (typeof editingSponsorblockValue === 'string' && editingSponsorblockValue ? editingSponsorblockValue : true)
            : false;
        const interval = parseInt(document.getElementById('edit-chan-interval').value, 10);
        
        try {
            await API.updateChannel(id, limit, sponsorblock, interval);
            editChannelModal.classList.remove('active');
            loadChannelsList();
        } catch (err) {
            alert(`Error updating channel: ${err.message}`);
        }
    });

    const uploadArtworkBtn = document.getElementById('upload-artwork-btn');
    const artworkInput = document.getElementById('edit-chan-artwork-input');
    const artworkStatus = document.getElementById('artwork-upload-status');
    const artworkPreview = document.getElementById('edit-artwork-preview');
    
    uploadArtworkBtn.addEventListener('click', async () => {
        const id = document.getElementById('edit-chan-id').value;
        const file = artworkInput.files[0];
        if (!file) {
            artworkStatus.textContent = 'Please select an image file first.';
            artworkStatus.style.color = 'var(--danger-color)';
            artworkStatus.style.display = 'block';
            return;
        }
        
        artworkStatus.textContent = 'Uploading...';
        artworkStatus.style.color = 'var(--text-secondary)';
        artworkStatus.style.display = 'block';
        
        try {
            await API.uploadArtwork(id, file);
            artworkStatus.textContent = 'Artwork uploaded successfully!';
            artworkStatus.style.color = 'var(--success-color)';
            artworkPreview.src = `/artwork/${encodeURIComponent(id)}.jpg?t=${Date.now()}`;
            loadChannelsList();
        } catch (err) {
            artworkStatus.textContent = `Upload failed: ${err.message}`;
            artworkStatus.style.color = 'var(--danger-color)';
        }
    });
}

export async function loadChannelsList() {
    channelsGrid.innerHTML = '<div style="color: var(--text-secondary);">Loading subscribed feeds...</div>';
    try {
        const channels = await API.getChannels();
        if (channels.length === 0) {
            channelsGrid.innerHTML = `
                <div style="grid-column: 1 / -1; text-align: center; padding: 3rem; color: var(--text-secondary);">
                    <p style="font-size: 1.25rem; margin-bottom: 1.25rem;">No feeds subscribed yet.</p>
                    <button id="channels-empty-btn" class="btn btn-primary">➕ Subscribe Now</button>
                </div>
            `;
            document.getElementById('channels-empty-btn').addEventListener('click', () => {
                addChannelBtn.click();
            });
            return;
        }
        
        channelsGrid.innerHTML = channels.map(c => {
            const lastCheckText = c.last_check 
                ? new Date(c.last_check * 1000).toLocaleString() 
                : 'Never';
            const nextCheckText = c.next_check 
                ? new Date(c.next_check * 1000).toLocaleString() 
                : 'Pending';
                
            const isCastria = isCastriaUrl(c.url);
            const isPawchive = c.url && c.url.toLowerCase().includes('pawchive.');
            const icon = isCastria ? '🎧' : isPawchive ? '📻' : '📺';
            const safeUrl = escapeHtml(safeHttpUrl(c.url));
            const escapedUrl = escapeHtml(c.url);
            const escapedId = escapeHtml(c.id);
            const escapedSponsorblock = escapeHtml(c.sponsorblock);
            const sbEnabled = Boolean(c.sponsorblock) && c.sponsorblock !== 'false';
            const sbLabel = typeof c.sponsorblock === 'string' && c.sponsorblock && c.sponsorblock !== 'true' && c.sponsorblock !== 'false'
                ? `Custom (${escapeHtml(c.sponsorblock)})`
                : (sbEnabled ? 'Remove Sponsors' : 'Disabled');

            const sourceMeta = isCastria
                ? `<span style="word-break: break-all;"><strong>Source:</strong> Castria · <code>${escapeHtml(c.url.replace(/^castria:/i, ''))}</code></span>`
                : `<span style="word-break: break-all;"><strong>Source URL:</strong> <a href="${safeUrl}" target="_blank" rel="noopener noreferrer">${escapedUrl}</a></span>`;
            const removalMeta = isCastria
                ? `<span><strong>Ads:</strong> Removed (Castria aligner)</span>`
                : `<span><strong>SponsorBlock:</strong> ${sbLabel}</span>`;
            
            return `
                <div class="card">
                    <div class="card-header" style="margin-bottom: 1rem;">
                        <h3 class="card-title">${icon} ${escapedId}</h3>
                        <span class="badge ${c.audio_count > 0 ? 'badge-success' : ''}">${escapeHtml(c.audio_count)} eps</span>
                    </div>
                    <div class="card-meta">
                        ${sourceMeta}
                        <span><strong>Keep Limit:</strong> Newer ${escapeHtml(c.limit)}</span>
                        ${removalMeta}
                        <span><strong>Interval:</strong> Every ${escapeHtml(c.check_interval_hours)} hr(s)</span>
                        <span><strong>Last Checked:</strong> ${escapeHtml(lastCheckText)}</span>
                        <span><strong>Next Check:</strong> ${escapeHtml(nextCheckText)}</span>
                    </div>
                    <div class="card-actions">
                        <button class="btn btn-sm btn-edit" data-id="${escapedId}" data-url="${escapedUrl}" data-limit="${escapeHtml(c.limit)}" data-sponsorblock="${escapedSponsorblock}" data-interval="${escapeHtml(c.check_interval_hours)}">Edit</button>
                        <button class="btn btn-sm btn-danger btn-delete" data-id="${escapedId}">Delete</button>
                    </div>
                </div>
            `;
        }).join('');
        
        // Setup action listeners
        document.querySelectorAll('.btn-edit').forEach(btn => {
            btn.addEventListener('click', () => {
                const id = btn.dataset.id;
                const rawSb = btn.dataset.sponsorblock;
                const sbEnabled = Boolean(rawSb) && rawSb !== 'false';
                editingSponsorblockValue = sbEnabled && rawSb !== 'true' ? rawSb : sbEnabled;

                document.getElementById('edit-chan-id').value = id;
                document.getElementById('edit-chan-url').value = btn.dataset.url;
                document.getElementById('edit-chan-limit').value = btn.dataset.limit;
                document.getElementById('edit-chan-sponsorblock').checked = sbEnabled;
                document.getElementById('edit-chan-interval').value = btn.dataset.interval;
                
                document.getElementById('edit-modal-title').textContent = `Edit Feed: ${id}`;
                
                // Reset file upload field and status
                document.getElementById('edit-chan-artwork-input').value = '';
                const artworkStatus = document.getElementById('artwork-upload-status');
                artworkStatus.style.display = 'none';
                artworkStatus.textContent = '';
                
                // Load current artwork preview
                const previewImg = document.getElementById('edit-artwork-preview');
                previewImg.onerror = () => {
                    previewImg.src = 'data:image/svg+xml;utf8,<svg xmlns="http://www.w3.org/2000/svg" width="60" height="60" viewBox="0 0 60 60"><rect width="60" height="60" fill="%232e2e2e"/><text x="50%" y="50%" dominant-baseline="middle" text-anchor="middle" font-size="24" fill="%23888">📻</text></svg>';
                };
                previewImg.src = `/artwork/${encodeURIComponent(id)}.jpg?t=${Date.now()}`;
                
                editChannelModal.classList.add('active');
            });
        });
        
        document.querySelectorAll('.btn-delete').forEach(btn => {
            btn.addEventListener('click', async () => {
                const id = btn.dataset.id;
                if (confirm(`Are you sure you want to delete ${id}? This will permanently remove all downloaded episodes, RSS feeds, and check history.`)) {
                    try {
                        await API.deleteChannel(id);
                        loadChannelsList();
                    } catch (err) {
                        alert(`Error deleting channel: ${err.message}`);
                    }
                }
            });
        });
        
    } catch (err) {
        channelsGrid.innerHTML = `<div style="color: var(--danger-color); grid-column: 1/-1;">Error: ${escapeHtml(err.message)}</div>`;
    }
}
