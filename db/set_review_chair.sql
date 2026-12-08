INSERT INTO meeting_app.review_chairs(user_id) VALUES (:'chair_id') ON CONFLICT DO NOTHING;
