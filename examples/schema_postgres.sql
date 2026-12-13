CREATE TABLE cust_master (
  cust_id TEXT PRIMARY KEY,
  cust_nm TEXT,
  email_addr TEXT CHECK (email_addr ~* '^[^@\s]+@[^@\s]+\.[a-z]{2,}$'),
  ph_no TEXT,
  signup_dt DATE,
  city TEXT CHECK (city IN ('Bengaluru', 'Delhi', 'Mumbai', 'Nagpur', 'Nashik', 'Pune', 'Thane'))
);

CREATE TABLE ord_hdr (
  ord_no TEXT PRIMARY KEY,
  cust_ref TEXT REFERENCES cust_master(cust_id),
  ord_dt DATE,
  ord_amt NUMERIC(14,2),
  stat_cd TEXT CHECK (stat_cd IN ('C', 'D', 'P', 'R'))
);

CREATE TABLE ord_hdr_items (
  ord_no TEXT NOT NULL REFERENCES ord_hdr(ord_no),
  line_no INT NOT NULL,
  sku TEXT NOT NULL,
  qty INT NOT NULL CHECK (qty > 0),
  PRIMARY KEY (ord_no, line_no)
);
