/**
 * R2 Photos - Google Photos style client-side SPA
 */

// State
const state = {
  currentView: 'photos', // 'photos' | 'albums' | 'favorites' | 'map' | 'stats'
  gridSize: localStorage.getItem('gp_grid_size') || 'medium', // 'small' | 'medium' | 'large'
  theme: localStorage.getItem('gp_theme') || (window.matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light'),
  photos: [],
  groupedPhotos: [],
  totalPhotos: 0,
  page: 1,
  limit: 36,
  hasMore: true,
  isLoading: false,
  activePhotoIndex: -1,
  activeAlbum: null,
  selectedYear: null,
  favoritesOnly: false,
  searchQuery: '',
  syncInterval: null,
  mapInstance: null,
  infoMapInstance: null,
  markers: [],
  imageObserver: null
};

// Initialize app on DOM ready
document.addEventListener('DOMContentLoaded', () => {
  initTheme();
  initGridSize();
  initImageObserver();
  initEventListeners();
  loadStatus();
  loadTimeline();
  loadPhotos(true);
  lucide.createIcons();
});

function initImageObserver() {
  if ('IntersectionObserver' in window) {
    state.imageObserver = new IntersectionObserver(
      (entries, observer) => {
        entries.forEach(entry => {
          if (entry.isIntersecting) {
            const img = entry.target;
            const src = img.dataset.src;
            if (src) {
              img.src = src;
              img.removeAttribute('data-src');
            }
            observer.unobserve(img);
          }
        });
      },
      { rootMargin: '300px 0px 300px 0px' }
    );
  }
}

/* ==========================================================================
   Theme & Display Grid Setup
   ========================================================================== */

function initTheme() {
  const html = document.documentElement;
  const themeIcon = document.getElementById('theme-icon');
  if (state.theme === 'dark') {
    html.classList.add('dark');
    themeIcon.setAttribute('data-lucide', 'sun');
  } else {
    html.classList.remove('dark');
    themeIcon.setAttribute('data-lucide', 'moon');
  }
  lucide.createIcons();
}

function toggleTheme() {
  state.theme = state.theme === 'dark' ? 'light' : 'dark';
  localStorage.setItem('gp_theme', state.theme);
  initTheme();
}

function initGridSize() {
  applyGridSize(state.gridSize);
}

function applyGridSize(size) {
  state.gridSize = size;
  localStorage.setItem('gp_grid_size', size);

  const btns = {
    small: document.getElementById('btn-zoom-small'),
    medium: document.getElementById('btn-zoom-medium'),
    large: document.getElementById('btn-zoom-large'),
  };

  Object.entries(btns).forEach(([k, btn]) => {
    if (k === size) {
      btn.className = 'p-1.5 rounded-full bg-white dark:bg-gpDarkHover text-gpBlue shadow-sm transition';
    } else {
      btn.className = 'p-1.5 rounded-full hover:bg-white dark:hover:bg-gpDarkHover text-gray-600 dark:text-gray-300 transition';
    }
  });

  // Update all photo grid elements
  document.querySelectorAll('.photo-grid').forEach(grid => {
    grid.classList.remove('grid-size-small', 'grid-size-medium', 'grid-size-large');
    grid.classList.add(`grid-size-${size}`);
  });
}

/* ==========================================================================
   Navigation & View Routing
   ========================================================================== */

function navigate(viewName) {
  state.currentView = viewName;
  state.page = 1;
  state.hasMore = true;

  // Update active sidebar item
  document.querySelectorAll('.nav-item').forEach(el => {
    const isTarget = el.dataset.nav === viewName;
    if (isTarget) {
      el.className = 'nav-item flex items-center gap-4 w-full px-4 py-3 rounded-full text-sm font-medium text-gpBlue bg-blue-50 dark:bg-blue-900/20 transition';
    } else {
      el.className = 'nav-item flex items-center gap-4 w-full px-4 py-3 rounded-full text-sm font-medium text-gray-700 dark:text-gray-300 hover:bg-gray-100 dark:hover:bg-gpDarkHover transition';
    }
  });

  // Hide all views
  document.getElementById('view-photos').classList.add('hidden');
  document.getElementById('view-albums').classList.add('hidden');
  document.getElementById('view-map').classList.add('hidden');
  document.getElementById('view-stats').classList.add('hidden');
  document.getElementById('timeline-quickbar').classList.remove('hidden');

  if (viewName === 'photos') {
    state.activeAlbum = null;
    state.selectedYear = null;
    state.favoritesOnly = false;
    document.querySelectorAll('.timeline-item').forEach(el => el.classList.remove('active'));
    document.getElementById('view-photos').classList.remove('hidden');
    loadPhotos(true);
  } else if (viewName === 'favorites') {
    state.activeAlbum = null;
    state.favoritesOnly = true;
    document.getElementById('view-photos').classList.remove('hidden');
    loadPhotos(true);
  } else if (viewName === 'albums') {
    document.getElementById('timeline-quickbar').classList.add('hidden');
    document.getElementById('view-albums').classList.remove('hidden');
    loadAlbums();
  } else if (viewName === 'map') {
    document.getElementById('timeline-quickbar').classList.add('hidden');
    document.getElementById('view-map').classList.remove('hidden');
    initMapView();
  } else if (viewName === 'stats') {
    document.getElementById('timeline-quickbar').classList.add('hidden');
    document.getElementById('view-stats').classList.remove('hidden');
    loadStatsView();
  }
}

/* ==========================================================================
   Data Loading: Photos & Infinite Scroll
   ========================================================================== */

async function loadPhotos(reset = false) {
  if (state.isLoading) return;
  if (!reset && !state.hasMore) return;

  state.isLoading = true;
  if (reset) {
    state.page = 1;
    state.photos = [];
    state.groupedPhotos = [];
    document.getElementById('timeline-container').innerHTML = '';
  }

  const loader = document.getElementById('timeline-loader');
  loader.classList.remove('hidden');

  const params = new URLSearchParams({
    page: state.page,
    limit: state.limit,
  });

  if (state.activeAlbum) params.append('album', state.activeAlbum);
  if (state.selectedYear) params.append('year', state.selectedYear);
  if (state.favoritesOnly) params.append('favorites_only', 'true');
  if (state.searchQuery) params.append('search', state.searchQuery);

  try {
    const res = await fetch(`/api/photos?${params.toString()}`);
    if (!res.ok) throw new Error('Failed to fetch photos');
    const data = await res.json();

    state.totalPhotos = data.total;
    state.hasMore = state.page < data.pages;

    if (reset && data.items.length === 0) {
      document.getElementById('empty-state').classList.remove('hidden');
    } else {
      document.getElementById('empty-state').classList.add('hidden');
    }

    updateFilterIndicator(data.total);

    appendPhotos(data.grouped, data.items);
    state.page++;
  } catch (err) {
    console.error('loadPhotos error:', err);
  } finally {
    state.isLoading = false;
    loader.classList.add('hidden');
    lucide.createIcons();
  }
}

function appendPhotos(newGrouped, flatItems) {
  const container = document.getElementById('timeline-container');
  const startIndex = state.photos.length;
  state.photos.push(...flatItems);

  let flatCounter = startIndex;

  newGrouped.forEach(group => {
    // Check if group for this date already exists in DOM
    const safeDateId = `date-group-${group.date}`;
    let groupEl = document.getElementById(safeDateId);
    let gridEl;

    if (!groupEl) {
      groupEl = document.createElement('div');
      groupEl.id = safeDateId;
      groupEl.className = 'date-group space-y-3';
      groupEl.dataset.date = group.date;

      // Group Header (Google Photos style date heading)
      const header = document.createElement('div');
      header.className = 'sticky top-0 py-2.5 bg-white/90 dark:bg-gpDarkBg/90 backdrop-blur z-10 flex items-center justify-between text-gray-800 dark:text-gray-200';
      header.innerHTML = `
        <div class="flex items-center gap-3">
          <h3 class="text-base sm:text-lg font-semibold tracking-tight">${group.formatted_date}</h3>
          <span class="text-xs text-gray-400 font-normal">(${group.photos.length} 枚)</span>
        </div>
      `;
      groupEl.appendChild(header);

      // Grid of photo cards
      gridEl = document.createElement('div');
      gridEl.className = `photo-grid grid grid-size-${state.gridSize}`;
      groupEl.appendChild(gridEl);
      container.appendChild(groupEl);
    } else {
      gridEl = groupEl.querySelector('.photo-grid');
    }

    group.photos.forEach(photo => {
      const photoIdx = flatCounter++;
      const card = createPhotoCard(photo, photoIdx);
      gridEl.appendChild(card);
    });
  });
}

function createPhotoCard(photo, photoIdx) {
  const card = document.createElement('div');
  card.className = 'photo-card rounded-xl group select-none bg-gray-200 dark:bg-gpDarkSurface';
  card.dataset.id = photo.id;
  card.dataset.index = photoIdx;

  const isVideo = photo.media_type === 'video';
  const durationText = photo.duration_sec
    ? `${Math.floor(photo.duration_sec / 60)}:${String(Math.floor(photo.duration_sec % 60)).padStart(2, '0')}`
    : '';

  const thumbUrl = `/api/photos/${photo.id}/thumbnail`;

  card.innerHTML = `
    <img
      data-src="${thumbUrl}"
      alt="${photo.title || photo.filename}"
      class="opacity-0 transition-opacity duration-300 w-full h-full object-cover"
      onload="this.classList.remove('opacity-0'); this.parentElement.classList.remove('animate-pulse')"
      onerror="this.src='/static/styles.css'; this.classList.remove('opacity-0')"
    />
    <!-- Gradient Overlay with Controls -->
    <div class="overlay absolute inset-0 bg-gradient-to-t from-black/60 via-transparent to-black/30 p-2.5 flex flex-col justify-between pointer-events-none">
      <div class="flex items-center justify-between">
        <!-- Select Checkmark (Future multi-select) -->
        <span class="w-6 h-6 rounded-full border-2 border-white/80 bg-black/20 flex items-center justify-center text-white"></span>
        <!-- Star Favorite Button -->
        <button class="btn-fav p-1 rounded-full text-white hover:text-yellow-400 pointer-events-auto transition" data-id="${photo.id}">
          <i data-lucide="star" class="w-4 h-4 ${photo.is_favorite ? 'fill-yellow-400 text-yellow-400' : ''}"></i>
        </button>
      </div>

      <!-- Bottom badges: Video duration, title -->
      <div class="flex items-center justify-between text-white text-xs">
        <span class="truncate max-w-[80%] font-medium text-[11px]">${photo.title || photo.filename}</span>
        ${isVideo ? `
          <span class="flex items-center gap-1 bg-black/60 px-1.5 py-0.5 rounded-md text-[10px] font-semibold">
            <i data-lucide="play" class="w-2.5 h-2.5 fill-current"></i>
            ${durationText}
          </span>
        ` : ''}
      </div>
    </div>
  `;

  const imgEl = card.querySelector('img');
  if (state.imageObserver) {
    state.imageObserver.observe(imgEl);
  } else {
    imgEl.src = thumbUrl;
  }

  // Click card to open lightbox
  card.addEventListener('click', (e) => {
    if (e.target.closest('.btn-fav')) {
      e.stopPropagation();
      handleFavoriteToggle(photo.id, card);
      return;
    }
    openLightbox(photoIdx);
  });

  return card;
}

async function handleFavoriteToggle(photoId, cardEl) {
  try {
    const res = await fetch(`/api/photos/${photoId}/favorite`, { method: 'POST' });
    if (!res.ok) return;
    const data = await res.json();
    const starIcon = cardEl.querySelector('.btn-fav i');
    if (data.is_favorite) {
      starIcon.classList.add('fill-yellow-400', 'text-yellow-400');
    } else {
      starIcon.classList.remove('fill-yellow-400', 'text-yellow-400');
    }
  } catch (err) {
    console.error('Failed to toggle favorite:', err);
  }
}

/* ==========================================================================
   Timeline Quick Scroller (Right Side Bar)
   ========================================================================== */

async function loadTimeline() {
  try {
    const res = await fetch('/api/timeline');
    if (!res.ok) return;
    const summary = await res.json();
    renderTimelineQuickBar(summary);
  } catch (err) {
    console.error('loadTimeline error:', err);
  }
}

function renderTimelineQuickBar(summary) {
  const container = document.getElementById('timeline-quickbar-inner');
  container.innerHTML = '';

  // Extract unique years
  const years = [...new Set(summary.map(s => s.year))].sort((a, b) => b - a);

  years.forEach(year => {
    const item = document.createElement('div');
    item.className = 'timeline-item';
    item.dataset.year = year;
    item.textContent = year;
    item.title = `${year}年の写真を表示`;

    if (state.selectedYear === year) {
      item.classList.add('active');
    }

    item.addEventListener('click', () => {
      handleYearSelect(year);
    });
    container.appendChild(item);
  });
}

function handleYearSelect(year) {
  // Update active style on quickbar
  document.querySelectorAll('.timeline-item').forEach(el => {
    if (parseInt(el.dataset.year, 10) === year) {
      el.classList.add('active');
    } else {
      el.classList.remove('active');
    }
  });

  // Check if year already exists in current loaded DOM
  const targetGroup = document.querySelector(`.date-group[data-date^="${year}"]`);
  if (targetGroup && !state.selectedYear) {
    targetGroup.scrollIntoView({ behavior: 'smooth' });
    return;
  }

  // Otherwise, filter specifically to this year and reload
  state.selectedYear = year;
  loadPhotos(true);
}

function updateFilterIndicator(totalCount) {
  const indicator = document.getElementById('filter-indicator');
  const textEl = document.getElementById('filter-indicator-text');
  const clearBtn = document.getElementById('btn-clear-year-filter');

  if (state.selectedYear || state.activeAlbum) {
    indicator.classList.remove('hidden');
    let label = '';
    if (state.selectedYear && state.activeAlbum) {
      label = `${state.selectedYear}年 • アルバム: ${state.activeAlbum}`;
    } else if (state.selectedYear) {
      label = `📅 ${state.selectedYear}年の写真 (${totalCount.toLocaleString()} 枚)`;
    } else if (state.activeAlbum) {
      label = `📁 アルバム: ${state.activeAlbum} (${totalCount.toLocaleString()} 枚)`;
    }
    textEl.textContent = label;

    clearBtn.onclick = () => {
      state.selectedYear = null;
      state.activeAlbum = null;
      document.querySelectorAll('.timeline-item').forEach(el => el.classList.remove('active'));
      indicator.classList.add('hidden');
      loadPhotos(true);
    };
  } else {
    indicator.classList.add('hidden');
  }
}

/* ==========================================================================
   Lightbox (Google Photos Style Media Viewer)
   ========================================================================== */

function openLightbox(photoIndex) {
  if (photoIndex < 0 || photoIndex >= state.photos.length) return;
  state.activePhotoIndex = photoIndex;
  const photo = state.photos[photoIndex];

  const lb = document.getElementById('lightbox');
  lb.classList.remove('hidden');

  updateLightboxContent(photo);
}

function closeLightbox() {
  const lb = document.getElementById('lightbox');
  lb.classList.add('hidden');
  const lbVideo = document.getElementById('lb-video');
  lbVideo.pause();
  lbVideo.src = '';
}

function nextLightboxPhoto() {
  if (state.activePhotoIndex < state.photos.length - 1) {
    openLightbox(state.activePhotoIndex + 1);
  }
}

function prevLightboxPhoto() {
  if (state.activePhotoIndex > 0) {
    openLightbox(state.activePhotoIndex - 1);
  }
}

async function updateLightboxContent(photo) {
  const lbTitle = document.getElementById('lb-title');
  const lbDate = document.getElementById('lb-date');
  const lbImg = document.getElementById('lb-image');
  const lbVideo = document.getElementById('lb-video');
  const lbDownload = document.getElementById('lb-btn-download');
  const lbFavIcon = document.getElementById('lb-fav-icon');

  lbTitle.textContent = photo.title || photo.filename;
  lbDate.textContent = photo.taken_at.replace('T', ' ');

  const fileUrl = `/api/photos/${photo.id}/file`;
  lbDownload.href = fileUrl;
  lbDownload.setAttribute('download', photo.filename);

  if (photo.is_favorite) {
    lbFavIcon.classList.add('fill-yellow-400', 'text-yellow-400');
  } else {
    lbFavIcon.classList.remove('fill-yellow-400', 'text-yellow-400');
  }

  if (photo.media_type === 'video') {
    lbImg.classList.add('hidden');
    lbVideo.classList.remove('hidden');
    lbVideo.src = fileUrl;
    lbVideo.play().catch(() => {});
  } else {
    lbVideo.pause();
    lbVideo.classList.add('hidden');
    lbImg.classList.remove('hidden');
    lbImg.src = fileUrl;
  }

  // Populate Inspector Side Panel with rich metadata
  populateInspector(photo);
  lucide.createIcons();
}

async function populateInspector(photo) {
  // Fetch full details if needed
  try {
    const res = await fetch(`/api/photos/${photo.id}`);
    const details = res.ok ? await res.json() : photo;

    document.getElementById('info-date').textContent = details.date_str;
    document.getElementById('info-time').textContent = details.taken_at.split('T')[1] || '';
    document.getElementById('info-filename').textContent = details.filename;

    const w = details.width || '-';
    const h = details.height || '-';
    const mp = details.width && details.height ? ` • ${(details.width * details.height / 1000000).toFixed(1)} MP` : '';
    document.getElementById('info-dimensions').textContent = `${w} x ${h}${mp}`;

    const mb = (details.size_bytes / (1024 * 1024)).toFixed(2);
    document.getElementById('info-filesize').textContent = `${mb} MB`;

    // Camera Section
    const camSection = document.getElementById('info-camera-section');
    if (details.camera_model || details.camera_make) {
      camSection.classList.remove('hidden');
      document.getElementById('info-camera').textContent = `${details.camera_make || ''} ${details.camera_model || ''}`.trim();
      document.getElementById('info-lens').textContent = details.lens_model || '';

      const parts = [];
      if (details.f_number) parts.push(`f/${details.f_number}`);
      if (details.exposure_time) parts.push(`${details.exposure_time}秒`);
      if (details.focal_length) parts.push(`${details.focal_length}mm`);
      if (details.iso) parts.push(`ISO ${details.iso}`);
      document.getElementById('info-exposure').textContent = parts.join(' • ');
    } else {
      camSection.classList.add('hidden');
    }

    // Album Section
    const albumSection = document.getElementById('info-album-section');
    if (details.album) {
      albumSection.classList.remove('hidden');
      document.getElementById('info-album').textContent = details.album;
    } else {
      albumSection.classList.add('hidden');
    }

    // Geo Location Section
    const geoSection = document.getElementById('info-geo-section');
    if (details.latitude && details.longitude) {
      geoSection.classList.remove('hidden');
      document.getElementById('info-coords').textContent = `${details.latitude.toFixed(5)}, ${details.longitude.toFixed(5)}`;
      renderInspectorMiniMap(details.latitude, details.longitude);
    } else {
      geoSection.classList.add('hidden');
    }

    // Takeout Description Section
    const takeoutSection = document.getElementById('info-takeout-section');
    if (details.description) {
      takeoutSection.classList.remove('hidden');
      document.getElementById('info-takeout-desc').textContent = `"${details.description}"`;
    } else {
      takeoutSection.classList.add('hidden');
    }
  } catch (err) {
    console.error('populateInspector error:', err);
  }
}

function renderInspectorMiniMap(lat, lon) {
  const container = document.getElementById('info-map');
  if (state.infoMapInstance) {
    state.infoMapInstance.remove();
  }
  state.infoMapInstance = L.map(container, {
    zoomControl: false,
    attributionControl: false
  }).setView([lat, lon], 13);

  L.tileLayer('https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png', {
    maxZoom: 18,
  }).addTo(state.infoMapInstance);

  L.circleMarker([lat, lon], {
    radius: 7,
    fillColor: '#1a73e8',
    color: '#ffffff',
    weight: 2,
    opacity: 1,
    fillOpacity: 0.9
  }).addTo(state.infoMapInstance);

  setTimeout(() => state.infoMapInstance.invalidateSize(), 200);
}

/* ==========================================================================
   Albums View
   ========================================================================== */

async function loadAlbums() {
  const grid = document.getElementById('albums-grid');
  grid.innerHTML = '<div class="col-span-full py-12 text-center text-gray-400">アルバムを読み込み中...</div>';

  try {
    const res = await fetch('/api/albums');
    if (!res.ok) return;
    const albums = await res.json();

    document.getElementById('albums-count-badge').textContent = `${albums.length} 件のアルバム`;
    grid.innerHTML = '';

    if (albums.length === 0) {
      grid.innerHTML = '<div class="col-span-full py-12 text-center text-gray-400">アルバムがまだありません</div>';
      return;
    }

    albums.forEach(alb => {
      const card = document.createElement('div');
      card.className = 'group cursor-pointer select-none';
      card.innerHTML = `
        <div class="aspect-square rounded-2xl overflow-hidden bg-gray-100 dark:bg-gpDarkSurface border border-gray-200 dark:border-gray-800 shadow-sm transition group-hover:shadow-md group-hover:scale-[1.02]">
          ${alb.cover_photo_id ? `
            <img src="/api/photos/${alb.cover_photo_id}/thumbnail" alt="${alb.album}" class="w-full h-full object-cover" />
          ` : `
            <div class="w-full h-full flex items-center justify-center text-gray-400">
              <i data-lucide="folder" class="w-12 h-12"></i>
            </div>
          `}
        </div>
        <div class="mt-2.5">
          <h4 class="font-semibold text-sm truncate text-gray-900 dark:text-gray-100">${alb.album}</h4>
          <p class="text-xs text-gray-500">${alb.count} 枚の写真</p>
        </div>
      `;

      card.addEventListener('click', () => {
        state.activeAlbum = alb.album;
        state.currentView = 'photos';
        document.getElementById('view-albums').classList.add('hidden');
        document.getElementById('view-photos').classList.remove('hidden');
        document.getElementById('timeline-quickbar').classList.remove('hidden');
        loadPhotos(true);
      });

      grid.appendChild(card);
    });

    lucide.createIcons();
  } catch (err) {
    console.error('loadAlbums error:', err);
  }
}

/* ==========================================================================
   Map View (Leaflet OpenStreetMap)
   ========================================================================== */

async function initMapView() {
  const container = document.getElementById('map-container');
  if (!state.mapInstance) {
    state.mapInstance = L.map(container).setView([36.2048, 138.2529], 5); // Center on Japan

    L.tileLayer('https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png', {
      maxZoom: 19,
      attribution: '© OpenStreetMap contributors'
    }).addTo(state.mapInstance);
  }

  // Clear existing markers
  state.markers.forEach(m => state.mapInstance.removeLayer(m));
  state.markers = [];

  try {
    const res = await fetch('/api/geo?limit=1000');
    if (!res.ok) return;
    const geoPhotos = await res.json();

    document.getElementById('map-photo-count').textContent = `${geoPhotos.length} 箇所の写真`;

    if (geoPhotos.length === 0) return;

    const bounds = [];
    geoPhotos.forEach(p => {
      const latLng = [p.latitude, p.longitude];
      bounds.push(latLng);

      const marker = L.circleMarker(latLng, {
        radius: 8,
        fillColor: '#1a73e8',
        color: '#ffffff',
        weight: 2,
        opacity: 1,
        fillOpacity: 0.85
      }).addTo(state.mapInstance);

      // Popup with thumbnail
      const popupHtml = `
        <div class="text-center font-sans p-1">
          <img src="/api/photos/${p.id}/thumbnail" class="w-32 h-24 object-cover rounded-lg mb-1 shadow-sm" />
          <p class="font-semibold text-xs truncate max-w-[8rem]">${p.title || p.filename}</p>
          <p class="text-[10px] text-gray-500">${p.date_str}</p>
        </div>
      `;
      marker.bindPopup(popupHtml);
      state.markers.push(marker);
    });

    if (bounds.length > 0) {
      state.mapInstance.fitBounds(bounds, { padding: [50, 50], maxZoom: 14 });
    }

    setTimeout(() => state.mapInstance.invalidateSize(), 200);
  } catch (err) {
    console.error('initMapView error:', err);
  }
}

/* ==========================================================================
   Statistics View
   ========================================================================== */

async function loadStatsView() {
  const container = document.getElementById('stats-cards');
  const r2Cards = document.getElementById('r2-free-tier-cards');
  container.innerHTML = '<div class="col-span-full py-8 text-center text-gray-400">読み込み中...</div>';
  if (r2Cards) r2Cards.innerHTML = '';

  try {
    const res = await fetch('/api/status');
    if (!res.ok) return;
    const data = await res.json();
    const st = data.stats;
    const usage = data.r2_usage || {};

    const totalMb = (st.total_bytes / (1024 * 1024)).toFixed(1);
    const totalGb = (st.total_bytes / (1024 * 1024 * 1024)).toFixed(2);
    const sizeDisplay = st.total_bytes > 1024 * 1024 * 1024 ? `${totalGb} GB` : `${totalMb} MB`;

    container.innerHTML = `
      <div class="p-6 rounded-3xl bg-gray-50 dark:bg-gpDarkSurface border border-gray-200 dark:border-gray-800 shadow-sm space-y-1">
        <p class="text-xs text-gray-500 uppercase font-semibold">総メディア数</p>
        <h3 class="text-3xl font-bold text-gpBlue">${st.total_count.toLocaleString()} <span class="text-sm font-normal text-gray-500">点</span></h3>
        <p class="text-xs text-gray-400">写真: ${st.image_count.toLocaleString()} • 動画: ${st.video_count.toLocaleString()}</p>
      </div>

      <div class="p-6 rounded-3xl bg-gray-50 dark:bg-gpDarkSurface border border-gray-200 dark:border-gray-800 shadow-sm space-y-1">
        <p class="text-xs text-gray-500 uppercase font-semibold">ストレージ使用量</p>
        <h3 class="text-3xl font-bold text-gray-800 dark:text-gray-100">${sizeDisplay}</h3>
        <p class="text-xs text-gray-400">Cloudflare R2 Bucket</p>
      </div>

      <div class="p-6 rounded-3xl bg-gray-50 dark:bg-gpDarkSurface border border-gray-200 dark:border-gray-800 shadow-sm space-y-1">
        <p class="text-xs text-gray-500 uppercase font-semibold">アルバム数</p>
        <h3 class="text-3xl font-bold text-purple-600">${st.album_count} <span class="text-sm font-normal text-gray-500">個</span></h3>
        <p class="text-xs text-gray-400">Takeout フォルダベース</p>
      </div>

      <div class="p-6 rounded-3xl bg-gray-50 dark:bg-gpDarkSurface border border-gray-200 dark:border-gray-800 shadow-sm space-y-1">
        <p class="text-xs text-gray-500 uppercase font-semibold">お気に入り</p>
        <h3 class="text-3xl font-bold text-yellow-500">${st.favorite_count} <span class="text-sm font-normal text-gray-500">枚</span></h3>
        <p class="text-xs text-gray-400">スター付きアイテム</p>
      </div>

      <div class="p-6 rounded-3xl bg-gray-50 dark:bg-gpDarkSurface border border-gray-200 dark:border-gray-800 shadow-sm space-y-1 sm:col-span-2">
        <p class="text-xs text-gray-500 uppercase font-semibold">記録期間</p>
        <h3 class="text-xl font-bold text-gray-800 dark:text-gray-100">
          ${st.earliest_date ? st.earliest_date.split('T')[0] : '-'} 〜 ${st.latest_date ? st.latest_date.split('T')[0] : '-'}
        </h3>
        <p class="text-xs text-gray-400">ライブラリ内の最古および最新の日付</p>
      </div>
    `;

    // Render Cloudflare R2 Free Tier Cards
    if (r2Cards && usage.limits) {
      document.getElementById('r2-usage-month-badge').textContent = `${usage.year_month}月 度`;

      const classAUsed = usage.used.class_a;
      const classALimit = usage.limits.class_a;
      const classARemain = usage.remaining.class_a;
      const classAPct = Math.min(100, Math.max(0.1, usage.percent_used.class_a));

      const classBUsed = usage.used.class_b;
      const classBLimit = usage.limits.class_b;
      const classBRemain = usage.remaining.class_b;
      const classBPct = Math.min(100, Math.max(0.1, usage.percent_used.class_b));

      r2Cards.innerHTML = `
        <!-- Class A Card -->
        <div class="p-6 rounded-3xl bg-gradient-to-br from-blue-500/5 via-blue-500/10 to-transparent dark:bg-gpDarkSurface border border-blue-200 dark:border-blue-900/60 shadow-sm space-y-4">
          <div class="flex items-center justify-between">
            <div>
              <span class="text-xs font-semibold uppercase tracking-wider text-gpBlue">Class A 操作 (リスト・書き込み)</span>
              <h4 class="text-2xl font-bold text-gray-900 dark:text-white mt-1">
                残り ${classARemain.toLocaleString()} <span class="text-sm font-normal text-gray-500">回</span>
              </h4>
            </div>
            <div class="w-12 h-12 rounded-2xl bg-blue-100 dark:bg-blue-900/40 text-gpBlue flex items-center justify-center font-bold text-sm">
              ${(100 - usage.percent_used.class_a).toFixed(1)}%
            </div>
          </div>

          <div class="space-y-1.5">
            <div class="w-full bg-gray-200 dark:bg-gray-700 h-2.5 rounded-full overflow-hidden">
              <div class="bg-gpBlue h-full rounded-full transition-all duration-500" style="width: ${classAPct}%"></div>
            </div>
            <div class="flex justify-between text-xs text-gray-500">
              <span>使用済: ${classAUsed.toLocaleString()} 回</span>
              <span>月間無料枠: ${classALimit.toLocaleString()} 回</span>
            </div>
          </div>
          <p class="text-[11px] text-gray-400">※ 写真一覧取得 (ListObjects) やフォルダスキャンで消費</p>
        </div>

        <!-- Class B Card -->
        <div class="p-6 rounded-3xl bg-gradient-to-br from-emerald-500/5 via-emerald-500/10 to-transparent dark:bg-gpDarkSurface border border-emerald-200 dark:border-emerald-900/60 shadow-sm space-y-4">
          <div class="flex items-center justify-between">
            <div>
              <span class="text-xs font-semibold uppercase tracking-wider text-emerald-600 dark:text-emerald-400">Class B 操作 (読み取り・表示)</span>
              <h4 class="text-2xl font-bold text-gray-900 dark:text-white mt-1">
                残り ${classBRemain.toLocaleString()} <span class="text-sm font-normal text-gray-500">回</span>
              </h4>
            </div>
            <div class="w-12 h-12 rounded-2xl bg-emerald-100 dark:bg-emerald-900/40 text-emerald-600 dark:text-emerald-400 flex items-center justify-center font-bold text-sm">
              ${(100 - usage.percent_used.class_b).toFixed(1)}%
            </div>
          </div>

          <div class="space-y-1.5">
            <div class="w-full bg-gray-200 dark:bg-gray-700 h-2.5 rounded-full overflow-hidden">
              <div class="bg-emerald-500 h-full rounded-full transition-all duration-500" style="width: ${classBPct}%"></div>
            </div>
            <div class="flex justify-between text-xs text-gray-500">
              <span>使用済: ${classBUsed.toLocaleString()} 回</span>
              <span>月間無料枠: ${classBLimit.toLocaleString()} 回</span>
            </div>
          </div>
          <p class="text-[11px] text-gray-400">※ 写真サムネイル取得 (GetObject) や大画面表示で消費</p>
        </div>
      `;
    }
  } catch (err) {
    console.error('loadStatsView error:', err);
  }
}

/* ==========================================================================
   R2 Status, Synchronization & Demo Generator
   ========================================================================== */

async function loadStatus() {
  try {
    const res = await fetch('/api/status');
    if (!res.ok) return;
    const data = await res.json();

    const badge = document.getElementById('storage-status-badge');
    const usedText = document.getElementById('storage-used-text');
    const countText = document.getElementById('storage-count-text');
    const progressBar = document.getElementById('storage-progress-bar');
    const demoBanner = document.getElementById('demo-banner');

    if (data.r2.connected) {
      badge.textContent = '接続中';
      badge.className = 'px-2 py-0.5 rounded-full text-[10px] font-semibold bg-green-100 dark:bg-green-900/30 text-green-700 dark:text-green-300';
    } else {
      badge.textContent = '未接続';
      badge.className = 'px-2 py-0.5 rounded-full text-[10px] font-semibold bg-amber-100 dark:bg-amber-900/30 text-amber-700 dark:text-amber-300';
    }

    const st = data.stats;
    const mb = (st.total_bytes / (1024 * 1024)).toFixed(1);
    usedText.textContent = `${mb} MB 使用中`;
    countText.textContent = `${st.total_count} 枚`;

    // Sidebar R2 Remaining requests text
    const sidebarReqText = document.getElementById('sidebar-r2-requests-text');
    if (sidebarReqText && data.r2_usage && data.r2_usage.remaining) {
      const bRemain = data.r2_usage.remaining.class_b;
      const bLimit = data.r2_usage.limits.class_b;
      const pct = ((bRemain / bLimit) * 100).toFixed(1);
      sidebarReqText.textContent = `残り ${pct}%`;
    }

    // Show setup banner if library is empty or R2 not connected
    if (st.total_count === 0 && !data.r2.connected) {
      demoBanner.classList.remove('hidden');
    } else {
      demoBanner.classList.add('hidden');
    }

    // Check ongoing sync
    if (data.sync.status === 'running') {
      showSyncToast(data.sync.scanned_count);
      startSyncPolling();
    }
  } catch (err) {
    console.error('loadStatus error:', err);
  }
}

async function triggerSync() {
  const syncBtn = document.getElementById('btn-sync-r2');
  const syncIcon = document.getElementById('sync-icon');
  syncIcon.classList.add('animate-spin');

  try {
    const res = await fetch('/api/sync', { method: 'POST' });
    const data = await res.json();
    if (!res.ok) {
      alert(data.detail || 'R2同期の開始に失敗しました。R2設定を確認してください。');
      openSettingsModal();
      return;
    }
    showSyncToast(0);
    startSyncPolling();
  } catch (err) {
    alert('同期リクエストエラー: ' + err.message);
  } finally {
    syncIcon.classList.remove('animate-spin');
  }
}

function startSyncPolling() {
  if (state.syncInterval) clearInterval(state.syncInterval);
  state.syncInterval = setInterval(async () => {
    try {
      const res = await fetch('/api/sync/status');
      if (!res.ok) return;
      const data = await res.json();

      if (data.status === 'running') {
        showSyncToast(data.scanned_count, data.total_media);
      } else {
        clearInterval(state.syncInterval);
        state.syncInterval = null;
        hideSyncToast();
        loadStatus();
        loadTimeline();
        loadPhotos(true);
      }
    } catch (err) {
      clearInterval(state.syncInterval);
    }
  }, 2000);
}

function showSyncToast(scanned, total) {
  const toast = document.getElementById('sync-toast');
  const text = document.getElementById('sync-toast-text');
  toast.classList.remove('hidden');
  text.textContent = total ? `R2をスキャン中... (${scanned}/${total}件)` : `R2をスキャン中... (${scanned}件)`;
}

function hideSyncToast() {
  document.getElementById('sync-toast').classList.add('hidden');
}

async function handleGenerateDemo() {
  const btn = document.getElementById('btn-generate-demo');
  btn.disabled = true;
  btn.innerHTML = '<i data-lucide="loader" class="w-4 h-4 animate-spin"></i> 生成中...';
  lucide.createIcons();

  try {
    const res = await fetch('/api/demo/generate', { method: 'POST' });
    const data = await res.json();
    alert(`🎉 ${data.count} 枚のサンプル写真とアルバムを生成しました！`);
    loadStatus();
    loadTimeline();
    loadPhotos(true);
  } catch (err) {
    alert('デモ生成に失敗しました: ' + err.message);
  } finally {
    btn.disabled = false;
    btn.innerHTML = '<i data-lucide="wand-2" class="w-4 h-4"></i> サンプル生成';
    lucide.createIcons();
  }
}

/* ==========================================================================
   Settings Modal (R2 Configuration)
   ========================================================================== */

async function openSettingsModal() {
  const modal = document.getElementById('settings-modal');
  modal.classList.remove('hidden');

  try {
    const res = await fetch('/api/config');
    if (!res.ok) return;
    const cfg = await res.json();

    document.getElementById('cfg-endpoint').value = cfg.endpoint_url || '';
    document.getElementById('cfg-key-id').value = cfg.access_key_id || '';
    document.getElementById('cfg-secret').value = cfg.secret_access_key || '';
    document.getElementById('cfg-bucket').value = cfg.bucket || '';
    document.getElementById('cfg-public-url').value = cfg.public_url || '';
    document.getElementById('cfg-prefix').value = cfg.prefix || 'takeout/';
  } catch (err) {
    console.error('Failed to load config:', err);
  }
}

function closeSettingsModal() {
  document.getElementById('settings-modal').classList.add('hidden');
  document.getElementById('cfg-status-message').classList.add('hidden');
}

async function saveSettings() {
  const payload = {
    endpoint_url: document.getElementById('cfg-endpoint').value,
    access_key_id: document.getElementById('cfg-key-id').value,
    secret_access_key: document.getElementById('cfg-secret').value,
    bucket: document.getElementById('cfg-bucket').value,
    public_url: document.getElementById('cfg-public-url').value,
    prefix: document.getElementById('cfg-prefix').value,
  };

  const statusMsg = document.getElementById('cfg-status-message');
  statusMsg.classList.remove('hidden');
  statusMsg.textContent = '接続テスト中...';

  try {
    const res = await fetch('/api/config', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload)
    });
    const result = await res.json();

    if (result.connected) {
      statusMsg.className = 'text-xs p-3 rounded-xl bg-green-100 dark:bg-green-900/30 text-green-800 dark:text-green-300';
      statusMsg.textContent = `✅ 接続成功: ${result.message}`;
      loadStatus();
    } else {
      statusMsg.className = 'text-xs p-3 rounded-xl bg-red-100 dark:bg-red-900/30 text-red-800 dark:text-red-300';
      statusMsg.textContent = `❌ 接続失敗: ${result.message}`;
    }
  } catch (err) {
    statusMsg.className = 'text-xs p-3 rounded-xl bg-red-100 dark:bg-red-900/30 text-red-800 dark:text-red-300';
    statusMsg.textContent = `エラー: ${err.message}`;
  }
}

/* ==========================================================================
   Event Listeners & Keybindings
   ========================================================================== */

function initEventListeners() {
  // Theme toggle
  document.getElementById('btn-theme-toggle').addEventListener('click', toggleTheme);

  // Grid Zoom buttons
  document.getElementById('btn-zoom-small').addEventListener('click', () => applyGridSize('small'));
  document.getElementById('btn-zoom-medium').addEventListener('click', () => applyGridSize('medium'));
  document.getElementById('btn-zoom-large').addEventListener('click', () => applyGridSize('large'));

  // Favorite toggle filter
  const btnFavFilter = document.getElementById('btn-fav-filter');
  btnFavFilter.addEventListener('click', () => {
    state.favoritesOnly = !state.favoritesOnly;
    if (state.favoritesOnly) {
      btnFavFilter.classList.add('text-yellow-400');
    } else {
      btnFavFilter.classList.remove('text-yellow-400');
    }
    loadPhotos(true);
  });

  // Sync button
  document.getElementById('btn-sync-r2').addEventListener('click', triggerSync);

  // Settings modal
  document.getElementById('btn-open-settings').addEventListener('click', openSettingsModal);
  document.getElementById('btn-save-config').addEventListener('click', saveSettings);

  // Demo generator button
  document.getElementById('btn-generate-demo').addEventListener('click', handleGenerateDemo);

  // Search input (debounced)
  let searchTimeout = null;
  const searchInput = document.getElementById('search-input');
  const searchClear = document.getElementById('search-clear-btn');

  searchInput.addEventListener('input', (e) => {
    clearTimeout(searchTimeout);
    const val = e.target.value.trim();
    if (val) {
      searchClear.classList.remove('hidden');
    } else {
      searchClear.classList.add('hidden');
    }
    searchTimeout = setTimeout(() => {
      state.searchQuery = val;
      loadPhotos(true);
    }, 350);
  });

  searchClear.addEventListener('click', () => {
    searchInput.value = '';
    searchClear.classList.add('hidden');
    state.searchQuery = '';
    loadPhotos(true);
  });

  // Lightbox navigation buttons
  document.getElementById('lb-btn-close').addEventListener('click', closeLightbox);
  document.getElementById('lb-btn-prev').addEventListener('click', prevLightboxPhoto);
  document.getElementById('lb-btn-next').addEventListener('click', nextLightboxPhoto);

  // Lightbox Favorite Toggle
  document.getElementById('lb-btn-fav').addEventListener('click', async () => {
    if (state.activePhotoIndex < 0) return;
    const photo = state.photos[state.activePhotoIndex];
    try {
      const res = await fetch(`/api/photos/${photo.id}/favorite`, { method: 'POST' });
      if (!res.ok) return;
      const data = await res.json();
      photo.is_favorite = data.is_favorite ? 1 : 0;
      const icon = document.getElementById('lb-fav-icon');
      if (photo.is_favorite) {
        icon.classList.add('fill-yellow-400', 'text-yellow-400');
      } else {
        icon.classList.remove('fill-yellow-400', 'text-yellow-400');
      }
    } catch (err) {
      console.error(err);
    }
  });

  // Lightbox Info Panel Toggle
  const lbInfoBtn = document.getElementById('lb-btn-info');
  const lbInfoPanel = document.getElementById('lb-info-panel');
  lbInfoBtn.addEventListener('click', () => {
    lbInfoPanel.classList.toggle('hidden');
    if (!lbInfoPanel.classList.contains('hidden') && state.infoMapInstance) {
      setTimeout(() => state.infoMapInstance.invalidateSize(), 200);
    }
  });
  document.getElementById('lb-btn-close-info').addEventListener('click', () => {
    lbInfoPanel.classList.add('hidden');
  });

  // Lightbox Fullscreen API
  document.getElementById('lb-btn-fullscreen').addEventListener('click', () => {
    if (!document.fullscreenElement) {
      document.getElementById('lightbox').requestFullscreen().catch(() => {});
    } else {
      document.exitFullscreen().catch(() => {});
    }
  });

  // Sidebar toggle for mobile
  document.getElementById('btn-toggle-sidebar').addEventListener('click', () => {
    const sidebar = document.getElementById('sidebar');
    sidebar.classList.toggle('hidden');
  });

  // Infinite Scroll & Scrollspy Trigger
  const scrollContainer = document.getElementById('main-scroll');
  let scrollspyTimeout = null;

  scrollContainer.addEventListener('scroll', () => {
    if (state.currentView !== 'photos') return;
    const { scrollTop, scrollHeight, clientHeight } = scrollContainer;

    // Infinite scroll
    if (scrollHeight - (scrollTop + clientHeight) < 400 && !state.isLoading && state.hasMore) {
      loadPhotos(false);
    }

    // Scrollspy for quickbar years (debounced)
    clearTimeout(scrollspyTimeout);
    scrollspyTimeout = setTimeout(() => {
      if (state.selectedYear) return;
      const groups = document.querySelectorAll('.date-group');
      for (const grp of groups) {
        const rect = grp.getBoundingClientRect();
        if (rect.top >= 50 && rect.top <= 400) {
          const dateStr = grp.dataset.date;
          if (dateStr) {
            const yr = parseInt(dateStr.split('-')[0], 10);
            document.querySelectorAll('.timeline-item').forEach(el => {
              if (parseInt(el.dataset.year, 10) === yr) {
                el.classList.add('active');
              } else {
                el.classList.remove('active');
              }
            });
          }
          break;
        }
      }
    }, 80);
  });

  // Keyboard Shortcuts
  document.addEventListener('keydown', (e) => {
    const lb = document.getElementById('lightbox');
    const isLbOpen = !lb.classList.contains('hidden');

    if (isLbOpen) {
      if (e.key === 'Escape') closeLightbox();
      if (e.key === 'ArrowRight') nextLightboxPhoto();
      if (e.key === 'ArrowLeft') prevLightboxPhoto();
      if (e.key === 'i' || e.key === 'I') lbInfoBtn.click();
      if (e.key === 'f' || e.key === 'F') document.getElementById('lb-btn-fav').click();
    } else {
      if (e.key === '/' && document.activeElement !== searchInput) {
        e.preventDefault();
        searchInput.focus();
      }
    }
  });
}
