function pca_stereo_dic(configPath)
% PCA stereo DIC bridge, run with MATLAB -batch in a dedicated process.
% Input and output use zero-based pixel and face indices. The MATLAB
% checkerboard, undistortion and triangulation functions use one-based pixels.
c = jsondecode(fileread(configPath));
visibility = get(groot,'defaultFigureVisible');
restoreFigures = onCleanup(@()set(groot,'defaultFigureVisible',visibility));
set(groot,'defaultFigureVisible','off');
assert(~isfile(c.output),'Choose a new output path.');
switch c.mode
    case 'calibrate'
        fprintf('PCA_PROGRESS 0 3\n');
        stereoParams = calibration(c,[c.height c.width]);
        result = geometry(stereoParams);
        checked = fullfile(c.work,'checked.mat');
        assert(~isfile(checked),'Use a fresh calibration work folder.');
        save(checked,'stereoParams');
    case 'import'
        fprintf('PCA_PROGRESS 0 2\n');
        data = load(c.mat,'DIC3D');
        assert(isfield(data,'DIC3D') && isfield(data.DIC3D,'DIC2Dinfo'), ...
            'Choose a DuoDIC step 3 DIC3Dstereo MAT file with the DIC3D structure.');
        result = unpack(data.DIC3D,c);
        fprintf('PCA_PROGRESS 1 2\n');
    case {'golf','analyze'}
        previous = path;
        restorePath = onCleanup(@()path(previous));
        addpath(genpath(fullfile(c.root,'DuoDIC')));
        % Ncorr caches the first call's pitch-dependent jump limit in its
        % MEX. Reset once per request in case a batch runs multiple jobs.
        clear ncorr_alg_rgdic
        assert(exist('ncorr_alg_rgdic','file')==3, ...
            'Ncorr is not compiled. Run the Phantom DIC setup in MATLAB before analyzing.');
        if strcmp(c.mode,'golf')
            result = golf(c);
        else
            result = analyze(c);
        end
    otherwise
        error('Unknown stereo DIC request.');
end
if ~strcmp(c.mode,'calibrate')
    assert(any(result.visible(:,1)),'No reference mesh. Check calibration and corresponding speckles.');
end
save(c.output,'-struct','result','-v7');
fprintf('PCA_PROGRESS 1 1\n');
end

function r = geometry(s)
assert(isa(s,'stereoParameters') && any(strcmpi(s.WorldUnits,{'mm','millimeters','millimetres'})), ...
    'Please use MATLAB stereo calibration with checkerboard dimensions in millimeters.');
pose = invert(s.PoseCamera2);
r.cameras = [0 0 0;pose.Translation];
r.baseline = norm(pose.Translation);
r.calibrationError = s.MeanReprojectionError;
r.rotation = cat(3,eye(3),pose.R);
% Only make a checkerboard drawing for a complete rectangular corner set.
xy = s.WorldPoints(:,1:2);
x = unique(xy(:,1)); y = unique(xy(:,2));
if numel(x)*numel(y)==size(xy,1) && numel(x)>1 && numel(y)>1
    lo = min(xy)-[min(diff(x)) min(diff(y))];
    hi = max(xy)+[min(diff(x)) min(diff(y))];
    outer = [lo;hi(1) lo(2);hi;lo(1) hi(2)];
    r.boardSquares = [numel(x)+1 numel(y)+1];
    poses = s.CameraParameters1.PatternExtrinsics;
    r.boards = zeros(4,3,numel(poses));
    for j=1:numel(poses)
        r.boards(:,:,j) = transformPointsForward(poses(j),[outer zeros(4,1)]);
    end
end
end

function r = unpack(d,c)
t = d.DIC2Dinfo;
n = t.nImages;
assert(n>=1 && numel(t.Points)==2*n && numel(t.ImPaths)==2*n && ...
    numel(d.Points3D)==n,'Expected a synchronized DuoDIC stereo result.');
r = geometry(d.stereoParams);
if isfield(t,'testNo') && isequal(t.testNo,2) && isfield(c,'root') && ...
        isequal(t.ImPaths{1},fullfile(c.root,'Golf','Test2','Event','Camera_1','frame_0001.tif'))
    r = golfDisplay(r,c.root,d.stereoParams);
end
r.points = cat(3,d.Points3D{:});
r.leftXY = cat(3,t.Points{1:n})-1;
r.rightXY = cat(3,t.Points{n+1:2*n})-1;
r.leftPaths = t.ImPaths(1:n);
r.rightPaths = t.ImPaths(n+1:2*n);
r.error = cat(2,d.reprojectionErrors{:});
r.cost = cat(2,d.corrComb{:});
r.faces = int32(d.Faces-1);
if isfield(d,'fit') && isfield(d,'residual') && isfield(d,'visible')
    % Preserve precomputed practice fits and the exact visibility decisions.
    r.aligned = cat(3,d.fit{:});
    r.residual = cat(2,d.residual{:});
    r.visible = cat(2,d.visible{:});
else
    % Standard DuoDIC step 3 lacks the local practice fit. Screen out
    % invalid points before the rigid alignment, including in the reference.
    good = (r.error<=1 & isfinite(r.cost) & r.cost<=.45);
    good = good & reshape(all(isfinite(r.points),2),[],n) & reshape(r.points(:,3,:),[],n)>0;
    good = good & good(:,1);
    r.aligned = nan(size(r.points)); r.residual = nan(size(good));
    r.visible = false(size(r.faces,1),n);
    for i=1:n
        ok = good(:,i);
        r.points(~ok,:,i) = nan;
        r.leftXY(~ok,:,i) = nan; r.rightXY(~ok,:,i) = nan;
        r.error(~ok,i) = nan; r.cost(~ok,i) = nan;
        [r.aligned(:,:,i),r.residual(:,i)] = rigidFit(r.points(:,:,1),r.points(:,:,i));
        r.visible(:,i) = all(ok(d.Faces),2);
    end
end
end

function [fit,residual] = rigidFit(reference,current)
ok = all(isfinite(current) & isfinite(reference),2);
fixed = reference(ok,:); moved = current(ok,:);
assert(nnz(ok)>=3 && rank(fixed-mean(fixed))>=2 && rank(moved-mean(moved))>=2, ...
    'Not enough common points for a rigid fit. Check speckles or shorten the frame range.');
[u,~,v] = svd((moved-mean(moved))'*(fixed-mean(fixed)));
rotation = u*diag([1 1 sign(det(u*v'))])*v';
fit = (current-mean(moved))*rotation+mean(fixed);
residual = vecnorm(fit-reference,2,2);
end

function r = golfDisplay(r,root,s)
% Optional rendering guides from this recording, never applied to measurements.
pairsFile = fullfile(root,'Guide','Golf-ground.csv');
ballFile = fullfile(root,'Guide','Geometry','Test2-ball.csv');
if ~isfile(pairsFile) || ~isfile(ballFile), return; end
pairs = readmatrix(pairsFile);
ball = readmatrix(ballFile);
a = undistortPoints(pairs(:,1:2),s.CameraParameters1);
b = undistortPoints(pairs(:,3:4),s.CameraParameters2);
[ground,err,front] = triangulate(a,b,s);
if ~all(front) || max(err)>=1, return; end
[~,~,axes] = svd(ground-mean(ground),0);
up = -axes(:,3)'*sign(axes(3,3));
bar = r.cameras(2,:)/r.baseline;
up = up-dot(up,bar)*bar;
r.up = up/norm(up);
r.groundZ = mean(ground)*r.up';
r.ballRadius = ball(4);
r.tee = reshape(ball(1:3),1,3)-r.up*ball(4);
end

function r = golf(c)
% Reuse the exact local matching and reconstruction functions, including
% their per-camera seeds. Only write to PCA's private scratch directory.
assert(ismember(c.test,[2 4]),'Select Golf Test 2 or Test 4.');
helperPath = tempname(c.work);
mkdir(helperPath);
for file = {'matchGolfStereo.m','golfReconstruct.m'}
    source = fullfile(c.root,'Guide','private',file{1});
    assert(isfile(source),'Install the Phantom DIC golf practice scripts to rebuild this test.');
    copyfile(source,helperPath);
end
addpath(helperPath);
cleanup = onCleanup(@()rmpath(helperPath));
fprintf('PCA_PROGRESS 0 1\n');
raw = matchGolfStereo(c.root,'',13,5,c.test);
[~,d] = golfReconstruct(c.root,raw);
r = unpack(d,c);
end

function s = calibration(c,imageSize)
if isfolder(c.calibration)
    validateattributes(c.square,{'double'},{'scalar','positive','finite'});
    [left,n1] = boardList(fullfile(c.calibration,'Camera_1'));
    [right,n2] = boardList(fullfile(c.calibration,'Camera_2'));
    assert(numel(left)>=6 && isequal(n1,n2), ...
        'Use at least six matched checkerboard TIFF pairs in Camera_1 and Camera_2, with the same frame numbers.');
    for file = [left right]
        info = imfinfo(file{1});
        assert(isscalar(info) && isequal([info.Height info.Width],imageSize), ...
            'Checkerboards and event images must have the same resolution. Use one frame per TIFF.');
    end
    [pts,dims,used] = detectCheckerboardPoints(left,right);
    fprintf('Checkerboard corners in %d of %d stereo pairs.\n',nnz(used),numel(left));
    if strcmp(c.mode,'calibrate'), fprintf('PCA_PROGRESS 1 3\n'); end
    assert(nnz(used)>=6,'Fewer than six usable board pairs. Check focus, orientation and checkerboard coverage.');
    world = patternWorldPoints('checkerboard',dims,c.square);
    [s,accepted] = estimateCameraParameters(pts,world,'ImageSize',imageSize,'WorldUnits','mm', ...
        'EstimateSkew',false,'EstimateTangentialDistortion',false,'NumRadialDistortionCoefficients',2);
    assert(nnz(accepted)>=6,'Add more checkerboard poses and verify both camera folders.');
    if strcmp(c.mode,'calibrate'), fprintf('PCA_PROGRESS 2 3\n'); end
else
    assert(isfile(c.calibration),'Choose a stereo calibration MAT file or a paired board folder.');
    vars = who('-file',c.calibration);
    if ismember('stereoParams',vars)
        saved = load(c.calibration,'stereoParams');
        s = saved.stereoParams;
    elseif ismember('calibrationSession',vars)
        saved = load(c.calibration,'calibrationSession');
        s = saved.calibrationSession.CameraParameters;
    else
        error('Choose a MAT file containing stereoParams or a saved Stereo Camera Calibrator session.');
    end
end
assert(isa(s,'stereoParameters'),'Choose stereo parameters for both cameras.');
assert(isequal(s.CameraParameters1.ImageSize,imageSize) && ...
    isequal(s.CameraParameters2.ImageSize,imageSize), ...
    'The calibration and recording have different image sizes. Check camera order and resolution.');
metrics = geometry(s);
assert(isfinite(metrics.baseline) && metrics.baseline>0,'Invalid camera baseline. Recheck calibration.');
assert(isfinite(metrics.calibrationError) && metrics.calibrationError<.8, ...
    'Calibration error %.3f px. Review checkerboard pairs in MATLAB and recalibrate before proceeding.', ...
    metrics.calibrationError);
fprintf('Stereo calibration %.3f px, %.2f mm baseline.\n',metrics.calibrationError,metrics.baseline);
end

function [paths,ids] = boardList(folder)
assert(isfolder(folder),'Choose a checkerboard folder containing Camera_1 and Camera_2.');
files = dir(folder);
names = {files(~[files.isdir]).name};
names = names(~startsWith(names,'.') & endsWith(lower(string(names)),[".tif" ".tiff"]));
assert(~isempty(names),'Each calibration folder must contain checkerboard TIFF files.');
[~,stems] = fileparts(string(names));
keys = regexp(stems,'[0-9]+$','match','once');
if all(strlength(keys)>0)
    [ids,order] = sort(str2double(keys));
    assert(numel(unique(ids))==numel(ids),'Duplicate board numbers. Use one image per pose in each folder.');
else
    [ids,order] = sort(stems);
end
paths = fullfile(folder,names(order));
end

function r = analyze(c)
% Match each view to the first left image. A moving crop bounds Ncorr's
% interpolation workspace, but all points are restored to full-image pixels.
n = numel(c.left);
assert(n>=2 && n==numel(c.right),'Choose at least two synchronized stereo pairs.');
paths = [c.left(:) c.right(:)];
first = imread(paths{1,1});
assert(ismatrix(first),'Use single-channel monochrome images.');
dims = [size(first,2) size(first,1)];
stereo = calibration(c,fliplr(dims));
r = geometry(stereo);
r.leftPaths = paths(:,1); r.rightPaths = paths(:,2);
rad = c.subset; step = c.pitch;
validateattributes(rad,{'double'},{'scalar','integer','>=',5,'<=',64});
validateattributes(step,{'double'},{'scalar','integer','>=',1,'<=',rad});
validateattributes(c.radius,{'double'},{'scalar','finite','>',rad,'<=',max(dims)});
center = c.center(:)';
seed = round(center);
if isfield(c,'seed1'), seed = round(c.seed1(:)'); end
target = c.seed2(:)';
assert(numel(center)==2 && numel(seed)==2 && numel(target)==2 && ...
    norm(center-seed)+rad<=c.radius && all([seed;target]>=rad,'all') && ...
    all([seed;target]<dims-rad,'all'), ...
    'Move the starting speckle inside the region with room for the full subset in both images.');
margin = ceil(1.5*c.radius)+2*rad+24;
origin = max(0,floor(center-margin));
% Ncorr requires the integer seed coordinates to be divisible by the pitch.
origin = origin+mod(seed-origin,step);
extent = min(dims,ceil(center+margin+1))-origin;
assert(prod(extent)<=8000000, ...
    'Reduce the region size to fit the Ncorr interpolation workspace in memory.');
local = seed-origin;
[x,y] = meshgrid(origin(1)+(0:extent(1)-1),origin(2)+(0:extent(2)-1));
mask = (x-center(1)).^2+(y-center(2)).^2<=c.radius^2;
grid = mask(1:step:end,1:step:end);
N = nnz(grid);
assert(N>=12 && grid(1+local(2)/step,1+local(1)/step), ...
    'The region is too small for this spacing. Increase its size or reduce the pitch.');
assert(N*n<=12000000, ...
    'Reduce the region, shorten the range, or increase grid spacing to fit the measurement in memory.');
x = x(1:step:end,1:step:end); y = y(1:step:end,1:step:end);
base = [x(grid) y(grid)]; clear x y;
roi = ncorr_class_roi;
roi.set_roi('load',struct('mask',mask,'cutoff',1));
region = roi.formatted();
diagram = int32(grid)-1;
ref = crop(first,origin,extent);
reference = ncorrImage(ref);
r.points = nan(N,3,n); r.aligned = nan(N,3,n); r.residual = nan(N,n);
r.leftXY = nan(N,2,n); r.rightXY = nan(N,2,n);
r.cost = nan(N,n); r.error = nan(N,n);
pred = [0 0 zeros(1,4);target-seed zeros(1,4)];
last = pred(:,1:2);
fprintf('PCA_PROGRESS 0 %d\n',2*n);
for i=1:n
    for camera=1:2
        index = 2*(i-1)+camera;
        if index==1
            pos = base; q = zeros(N,1);
        else
            frame = imread(paths{i,camera});
            assert(isequal(size(frame),fliplr(dims)) && isa(frame,class(first)), ...
                'Image dimensions and pixel type must match in both sequences.');
            offset = min(dims-extent,max(0,origin+round(pred(camera,1:2))));
            img = crop(frame,offset,extent);
            p = [local pred(camera,:) 0];
            p(3:4) = p(3:4)+origin-offset;
            p = seedMatch(ref,img,p,rad,index==2);
            assert(isfinite(p(9)) && p(9)<=.45, ...
                'Lost the seed in camera %d at pair %d. Match a clearer speckle in both views or shorten the range.',camera,i);
            info = struct('paramvector',p,'num_region',int32(0),'num_thread',int32(0),'computepoints',int32(N));
            [d,status] = ncorr_alg_rgdic(reference,ncorrImage(img),region,info,diagram, ...
                int32(rad),int32(step-1),1e-6,int32(60),true,int32(index-1),int32(2*n));
            assert(status==out.success,'Ncorr stopped at camera %d, pair %d.',camera,i);
            uv = p(3:4)+offset-origin;
            delta = uv-last(camera,:);
            if i==1, delta = [0 0]; end
            pred(camera,:) = [uv+delta p(5:8)];
            last(camera,:) = uv;
            pos = base+[d.plot_u(grid) d.plot_v(grid)]+offset-origin;
            q = d.plot_corrcoef(grid);
            q(~d.plot_validpoints(grid) | any(pos<0 | pos>dims-1,2)) = inf;
        end
        if camera==1
            r.leftXY(:,:,i) = pos; cost1 = q;
        else
            r.rightXY(:,:,i) = pos;
        end
        fprintf('PCA_PROGRESS %d %d\n',index,2*n);
    end
    % Ncorr's difference cost is lower for closer matches. The worse view
    % must pass, then require a physically valid stereo reconstruction.
    cost = max(cost1,q);
    ok = isfinite(cost1) & isfinite(q) & cost<=.45 & ...
        all(isfinite([r.leftXY(:,:,i) r.rightXY(:,:,i)]),2);
    if i>1, ok = ok & refGood; end
    assert(nnz(ok)>=6,'Not enough matched speckles at pair %d. Check the seed or select a larger region.',i);
    a = undistortPoints(r.leftXY(ok,:,i)+1,stereo.CameraParameters1);
    b = undistortPoints(r.rightXY(ok,:,i)+1,stereo.CameraParameters2);
    front = false(N,1);
    [r.points(ok,:,i),r.error(ok,i),front(ok)] = triangulate(a,b,stereo);
    ok = ok & front & r.error(:,i)<=.65 & all(isfinite(r.points(:,:,i)),2);
    if i==1
        faces = gridFaces(grid);
        test = faces(all(ok(faces),2),:);
        assert(size(test,1)>=6,'Too few triangles. Check stereo camera order, calibration and speckle positions.');
        lengths = edges(r.points(:,:,i),test);
        spacing = median(lengths(:));
        keep = soundFaces(r.points(:,:,i),test,lengths,3*spacing);
        F = test(keep,:);
        limit = 2.5*lengths(keep,:);
        assert(size(F,1)>=6,'No coherent surface. Check camera order, calibration and the seed locations.');
        r.faces = int32(F-1);
        r.visible = false(size(F,1),n);
    end
    use = all(ok(F),2) & soundFaces(r.points(:,:,i),F,edges(r.points(:,:,i),F),limit);
    assert(nnz(use)>=3,'Too little connected surface at pair %d. Reduce the range or choose a clearer region.',i);
    r.visible(:,i) = use;
    ok(:) = false; ok(F(use,:)) = true;
    if i==1, refGood = ok; end
    r.points(~ok,:,i) = nan; r.error(~ok,i) = nan;
    r.leftXY(~ok,:,i) = nan; r.rightXY(~ok,:,i) = nan;
    r.cost(ok,i) = cost(ok);
    [r.aligned(:,:,i),r.residual(:,i)] = rigidFit(r.points(:,:,1),r.points(:,:,i));
    fprintf('Pair %d, %d nodes, %d faces, median error %.3f px\n',i,nnz(ok),nnz(use),median(r.error(ok,i)));
end
end

function img = crop(frame,origin,extent)
assert(isa(frame,'uint8') || isa(frame,'uint16'),'Use 8-bit or 16-bit monochrome TIFF files.');
img = im2double(frame(origin(2)+(1:extent(2)),origin(1)+(1:extent(1))));
img = img-imgaussfilt(img,5);
end

function s = ncorrImage(g)
im = ncorr_class_img;
im.set_img('load',struct('img',.5+g/2,'name','PCA','path',''));
s = im.formatted();
end

function f = gridFaces(grid)
idx = zeros(size(grid)); idx(grid) = 1:nnz(grid);
a = idx(1:end-1,1:end-1); b = idx(1:end-1,2:end);
c = idx(2:end,1:end-1); d = idx(2:end,2:end);
f = [a(:) c(:) d(:);a(:) d(:) b(:)];
f = f(all(f>0,2),:);
end

function len = edges(x,f)
a = x(f(:,2),:)-x(f(:,1),:); b = x(f(:,3),:)-x(f(:,1),:);
len = [vecnorm(a,2,2) vecnorm(b,2,2) vecnorm(a-b,2,2)];
end

function keep = soundFaces(x,f,len,limit)
a = x(f(:,2),:)-x(f(:,1),:); b = x(f(:,3),:)-x(f(:,1),:);
keep = all(len<limit,2) & vecnorm(cross(a,b,2),2,2)>.03*max(len,[],2).^2;
end

function best = seedMatch(reference,current,p,rad,stereo)
% Warm start only the seed. Ncorr fits each surrounding subset directly
% to the original left image, including for the second camera.
[x,y] = meshgrid(-rad:rad);
disk = x.^2+y.^2<=rad^2;
x = x(disk); y = y(disk);
a = reference(sub2ind(size(reference),p(2)+1+y,p(1)+1+x));
a = a-mean(a);
assert(norm(a)>1e-7,'The reference patch has no texture. Select a visible group of speckles.');
a = a/norm(a);
J = griddedInterpolant(current,'cubic','none');
best = refine(a,x,y,J,p);
if ~stereo && best(9)<.38, return; end
% Across views the pattern can rotate and foreshorten significantly. Rank
% candidate shifts, scales and rotations with circular normalized correlation
% and refine the strongest candidates with a subpixel affine fit.
k = min(rad,14);
[u,v] = meshgrid(-k:k); weight = double(u.^2+v.^2<=k^2);
mu = round(p(1:2)+p(3:4))+1;
span = min(18,max(k,8));
fx = max(1,mu(1)-span-k):min(size(current,2),mu(1)+span+k);
fy = max(1,mu(2)-span-k):min(size(current,1),mu(2)+span+k);
if min(numel(fx),numel(fy))<2*k+1, return; end
search = current(fy,fx);
scale = sqrt(max(eps,conv2(search.^2,weight,'valid')-conv2(search,weight,'valid').^2/nnz(weight)));
scores = -inf(72,1); candidates = repmat(p,72,1); j = 0;
for factor = [1 .85 1.18]
    for angle = -180:15:165
        j = j+1;
        A = factor*[cosd(angle) -sind(angle);sind(angle) cosd(angle)];
        xy = A\[u(:) v(:)]';
        kernel = reshape(interp2(reference,p(1)+1+xy(1,:),p(2)+1+xy(2,:),'linear',0),size(u));
        kernel = weight.*(kernel-mean(kernel(weight>0)));
        score = conv2(search,rot90(kernel,2),'valid')./(scale*max(norm(kernel(:)),eps));
        [scores(j),idx] = max(score(:));
        [iy,ix] = ind2sub(size(score),idx);
        candidates(j,3:4) = [fx(ix+k) fy(iy+k)]-1-p(1:2);
        candidates(j,5:8) = reshape((A-eye(2))',1,4);
    end
end
[~,order] = sort(scores,'descend');
for j=order(1:5)'
    trial = refine(a,x,y,J,candidates(j,:));
    if trial(9)<best(9), best = trial; end
end
end

function best = refine(a,x,y,J,p)
% Gauss-Newton step for zero-mean, unit-norm patch differences. Parameter
% order is Ncorr's [x y u v du/dx du/dy dv/dx dv/dy cost].
best = p; best(9) = inf;
for k=1:40
    u = p(1)+1+x+p(3)+p(5)*x+p(6)*y;
    v = p(2)+1+y+p(4)+p(7)*x+p(8)*y;
    b = J(v,u); b = b-mean(b); z = norm(b);
    if ~isfinite(z) || z<1e-7, return; end
    b = b/z; p(9) = sum((b-a).^2);
    if p(9)<best(9), best = p; end
    gx = (J(v,u+.05)-J(v,u-.05))*10;
    gy = (J(v+.05,u)-J(v-.05,u))*10;
    H = [gx gy gx.*x gx.*y gy.*x gy.*y];
    H = (H-mean(H))/z;
    H = H-b*(b'*H);
    if any(~isfinite(H),'all') || rcond(H'*H)<1e-12, return; end
    dp = H\(a-b);
    if norm(dp)<1e-6, return; end
    p(3:8) = p(3:8)+dp';
    A = eye(2)+reshape(p(5:8),2,2)';
    if det(A)<.2 || norm(A)>3, return; end
end
end
